#!/usr/bin/env python3
"""
Reusable end-to-end voice timbre/texture cloning & video dialogue replacement CLI.

Pipeline:
  1. Upload source video audio to the RTX 6000D GPU server via bastion SSH ProxyCommand
  2. Separate vocals & BGM using live HTDemucs service (stemsep :9202)
  3. Slice pure reference speaker clips and synthesize target dialogue via:
       - qwen3       : Qwen3-TTS-12Hz-1.7B-Base (127.0.0.1:9201)
       - indextts2.5 : IndexTTS-2.5 persistent container (127.0.0.1:9210, GPU 2)
  4. Apply local acoustic texture matching (1/3-octave bounded spectral EQ,
     HF bandwidth roll-off alignment, soft vocal compression, subtle early reflections,
     and active-speech RMS matching)
  5. Splice into separated vocal track with cosine crossfades & remix with untouched BGM
  6. Optionally replace hard-burned bottom subtitles and mux final MP4

Example:
  VOICE_SWAP_SSH_PASS='...' python3 voice_swap_cli.py \
    --input 模板视频.mp4 \
    --output out.mp4 \
    --model indextts2.5 \
    --ref-segments "0.22-3.76,12.68-15.45,21.32-24.06" \
    --ref-text "你说芯片是卖得贵重要，还是卖得多重要。贵和多，对我都不重要。按时回款，对我很重要。" \
    --text "宁德时代，对我很重要。" \
    --replace-start 21.30 --replace-end 24.10 \
    --pause-slots "21.30-22.34,23.08-24.08" \
    --subtitle "宁德时代对我很重要" --sub-start 21.28 --sub-end 24.15
"""
import argparse
import base64
import json
import math
import os
import shlex
import subprocess
import tempfile
import wave
import numpy as np
from PIL import Image, ImageDraw, ImageFont


DEFAULT_BASTION_HOST = "nd@211.143.159.218"
DEFAULT_BASTION_PORT = "8224"
DEFAULT_BASTION_KEY = os.path.expanduser("~/.ssh/bastion_ed251030")
DEFAULT_GPU_HOST = "nd@10.157.64.50"
DEFAULT_REMOTE_WORK = "/home/nd/voice_swap/cli_tmp"


def build_proxy_cmd(bastion_host, bastion_port, bastion_key):
    return (
        f"ProxyCommand=ssh -i {bastion_key} -o IdentitiesOnly=yes "
        f"-o PreferredAuthentications=publickey -o ControlMaster=no "
        f"-o ControlPath=none -o StrictHostKeyChecking=no "
        f"-p {bastion_port} -W %h:%p {bastion_host}"
    )


def run_expect_ssh_or_scp(spawn_args, password, timeout=180):
    quoted = " ".join("{" + str(a) + "}" for a in spawn_args)
    script = (
        f"set timeout {timeout}\n"
        f"log_user 1\n"
        f"spawn {quoted}\n"
        f"expect {{\n"
        f'    -re "(?i)password:" {{ send "{password}\\r"; exp_continue }}\n'
        f"    eof\n"
        f"}}\n"
        f"lassign [wait] pid spawnid os_err status\n"
        f"exit $status\n"
    )
    res = subprocess.run(["expect"], input=script, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Remote command failed with exit code {res.returncode}")


def read_wav_float(path):
    with wave.open(path, "rb") as w:
        sr, ch, sw, nf = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(nf)
    assert sw == 2, f"Expected 16-bit PCM WAV, got {sw*8}-bit"
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32).reshape(nf, ch) / 32768.0, sr


def write_wav_float(path, arr, sr):
    if arr.ndim == 1:
        arr = arr[:, None]
    pcm = (np.clip(arr, -0.999, 0.999) * 32767.0).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(pcm.shape[1])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def resample_wav(src, dst, sr=44100, ac=1, atempo=None):
    af = []
    if atempo is not None and abs(atempo - 1.0) > 0.015:
        af.append(f"atempo={max(0.84, min(1.18, float(atempo))):.4f}")
    af.append(f"aresample={sr}:filter_size=64")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", src, "-af", ",".join(af),
         "-ac", str(ac), "-ar", str(sr), "-acodec", "pcm_s16le", dst],
        check=True,
    )


def estimate_spectrum(mono, sr, n_fft=2048, hop=512):
    win = np.hanning(n_fft).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    thresh = float(np.sqrt(np.mean(mono ** 2))) * 0.35 + 1e-7
    specs = []
    for i in range(0, len(mono) - n_fft, hop):
        frame = mono[i:i + n_fft]
        if float(np.sqrt(np.mean(frame ** 2))) >= thresh:
            specs.append(np.abs(np.fft.rfft(frame * win)) + 1e-7)
    mean_mag = np.sqrt(np.mean(np.stack(specs, axis=0) ** 2, axis=0))
    return freqs, 20.0 * np.log10(mean_mag + 1e-7)


def smooth_log_freq(freqs, curve_db, oct_sigma=0.25):
    out = np.copy(curve_db)
    valid = freqs > 20.0
    logf = np.log2(np.maximum(freqs, 20.0))
    for i in range(len(freqs)):
        if valid[i]:
            w = np.exp(-0.5 * ((logf - logf[i]) / oct_sigma) ** 2) * valid
            out[i] = float(np.sum(w * curve_db) / (np.sum(w) + 1e-9))
    return out


def match_vocal_texture(cand_mono, ref_freqs, ref_db, sr, target_rms_db, eq_strength=0.72, reverb_wet=0.05):
    freqs, src_db = estimate_spectrum(cand_mono, sr)
    core = (freqs >= 200.0) & (freqs <= 3500.0)
    delta = (ref_db - float(np.mean(ref_db[core]))) - (src_db - float(np.mean(src_db[core])))
    delta_s = smooth_log_freq(freqs, delta, oct_sigma=0.25)

    gain_db = np.clip(delta_s * eq_strength, -5.5, 5.5)
    gain_db[freqs < 70.0] = -12.0
    hf = freqs > 10500.0
    gain_db[hf] = np.clip(delta_s[hf] * 0.85, -18.0, 2.0)

    ir_full = np.fft.irfft(10.0 ** (gain_db / 20.0))
    fir_len = 513
    half = fir_len // 2
    fir = (np.concatenate([ir_full[-half:], ir_full[:half + 1]]) * np.hanning(fir_len)).astype(np.float32)
    eq_sig = np.convolve(cand_mono, fir, mode="same").astype(np.float32)

    # Gentle soft-knee film dialogue compression
    w_env = int(sr * 0.015)
    env = np.sqrt(np.convolve(eq_sig ** 2, np.ones(w_env, dtype=np.float32) / w_env, mode="same") + 1e-10)
    thresh = 10.0 ** (-16.0 / 20.0)
    comp = eq_sig * (np.maximum(env / thresh, 1.0) ** (1.0 / 1.8 - 1.0))

    # Subtle scene early reflections
    if reverb_wet > 0:
        wet = np.zeros_like(comp)
        for ms, amp in [(11.5, 0.48), (23.0, 0.32), (38.5, 0.20)]:
            d = int(sr * ms / 1000.0)
            if d < len(comp):
                wet[d:] += comp[:-d] * amp
        lp = np.zeros_like(wet)
        acc = 0.0
        for i in range(len(wet)):
            acc = 0.35 * wet[i] + 0.65 * acc
            lp[i] = acc
        proc = comp * (1.0 - reverb_wet * 0.3) + lp * reverb_wet
    else:
        proc = comp

    active = np.abs(proc) > (float(np.max(np.abs(proc))) * 0.08 + 1e-6)
    cur_db = 20.0 * math.log10(float(np.sqrt(np.mean(proc[active] ** 2))) + 1e-7) if np.any(active) else -20.0
    gain = 10.0 ** ((target_rms_db - cur_db) / 20.0)
    return (np.tanh(proc * gain * 0.92) / 0.92).astype(np.float32)


def trim_silence(x, sr, rel=0.045, pad_s=0.025):
    hop, win = int(sr * 0.005), int(sr * 0.015)
    thresh = float(np.max(np.abs(x))) * rel + 1e-7
    hits = [i for i in range(0, max(1, len(x) - win), hop) if float(np.sqrt(np.mean(x[i:i + win] ** 2))) > thresh]
    if not hits:
        return x
    pad = int(sr * pad_s)
    return x[max(0, hits[0] - pad):min(len(x), hits[-1] + win + pad)]


def split_two_clauses(mono, sr):
    tr = trim_silence(mono, sr)
    n = len(tr)
    w = int(sr * 0.06)
    best_i, best_e = n // 2, 1e9
    for i in range(int(n * 0.30), int(n * 0.70), int(sr * 0.01)):
        e = float(np.mean(tr[i:i + w] ** 2))
        if e < best_e:
            best_e, best_i = e, i
    return trim_silence(tr[:best_i], sr), trim_silence(tr[best_i:], sr)


def active_rms_db(x):
    mask = np.abs(x) > (float(np.max(np.abs(x))) * 0.08 + 1e-6)
    return 20.0 * math.log10(float(np.sqrt(np.mean(x[mask] ** 2))) + 1e-7) if np.any(mask) else -12.0


def replace_subtitle_and_mux(src_video, new_audio_wav, out_video, subtitle, sub_start, sub_end, font_path, font_size, cx, cy, stroke_width):
    # Probe width/height/fps
    probe = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate", "-of", "json", src_video]
    ))
    st = probe["streams"][0]
    W, H = int(st["width"]), int(st["height"])
    num, den = map(int, st["r_frame_rate"].split("/"))
    fps = num / den

    y0, y1 = max(0, cy - 29), min(H, cy + 33)
    x0, x1 = max(0, cx - 214), min(W, cx + 214)
    bh, bw = y1 - y0, x1 - x0

    alpha_v = np.linspace(0.0, 1.0, bh, dtype=np.float32)[:, None, None]
    mask = np.ones((bh, bw), dtype=np.float32)
    for k in range(6):
        w = (k + 1) / 7.0
        mask[k, :] = np.minimum(mask[k, :], w)
        mask[bh - 1 - k, :] = np.minimum(mask[bh - 1 - k, :], w)
        mask[:, k] = np.minimum(mask[:, k], w)
        mask[:, bw - 1 - k] = np.minimum(mask[:, bw - 1 - k], w)
    mask3 = mask[:, :, None]

    font = ImageFont.truetype(font_path, font_size)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(ov).text(
        (cx, cy), subtitle, font=font,
        fill=(255, 255, 255, 255), stroke_width=stroke_width, stroke_fill=(0, 0, 0, 255), anchor="mm",
    )
    ov_arr = np.array(ov, dtype=np.float32)
    ov_rgb, ov_a = ov_arr[y0:y1, x0:x1, :3], ov_arr[y0:y1, x0:x1, 3:4] / 255.0

    dec = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", src_video, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE,
    )
    enc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", f"{num}/{den}", "-i", "-",
         "-i", new_audio_wav, "-map", "0:v:0", "-map", "1:a:0",
         "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", "-shortest", out_video],
        stdin=subprocess.PIPE,
    )
    frame_bytes = W * H * 3
    idx = 0
    while True:
        buf = dec.stdout.read(frame_bytes)
        if len(buf) < frame_bytes:
            break
        t = idx / fps
        if sub_start <= t <= sub_end:
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(H, W, 3).copy()
            roi = frame[y0:y1, x0:x1]
            if int(((roi[:, :, 0] > 210) & (roi[:, :, 1] > 210) & (roi[:, :, 2] > 210)).sum()) > 800:
                flt = frame.astype(np.float32)
                top_s = flt[max(0, y0 - 4):y0, x0:x1].mean(axis=0, keepdims=True)
                bot_s = flt[y1:min(H, y1 + 4), x0:x1].mean(axis=0, keepdims=True)
                clean = mask3 * ((1.0 - alpha_v) * top_s + alpha_v * bot_s) + (1.0 - mask3) * flt[y0:y1, x0:x1]
                frame[y0:y1, x0:x1] = np.clip(ov_a * ov_rgb + (1.0 - ov_a) * clean, 0, 255).astype(np.uint8)
            enc.stdin.write(frame.tobytes())
        else:
            enc.stdin.write(buf)
        idx += 1
    dec.stdout.close()
    enc.stdin.close()
    dec.wait()
    if enc.wait() != 0:
        raise RuntimeError("ffmpeg subtitle mux failed")


def main():
    ap = argparse.ArgumentParser(description="Voice cloning + acoustic texture matching + video dialogue replacement")
    ap.add_argument("--input", required=True, help="Source MP4 video")
    ap.add_argument("--output", required=True, help="Output MP4 video")
    ap.add_argument("--text", required=True, help="Target replacement dialogue text")
    ap.add_argument("--model", choices=["qwen3", "indextts2.5"], default="qwen3", help="Voice cloning model on 6000D")
    ap.add_argument("--ref-segments", required=True, help="Comma-separated speaker intervals in seconds, e.g. '0.22-3.76,12.68-15.45'")
    ap.add_argument("--ref-text", default="", help="Exact transcript of --ref-segments (required for qwen3 ICL)")
    ap.add_argument("--emo-segment", default="", help="Optional emotion reference interval 'start-end' for indextts2.5")
    ap.add_argument("--emo-alpha", type=float, default=0.7, help="Emotion reference strength for indextts2.5")
    ap.add_argument("--replace-start", type=float, required=True, help="Start timestamp (s) to clear original vocal")
    ap.add_argument("--replace-end", type=float, required=True, help="End timestamp (s) to clear original vocal")
    ap.add_argument("--pause-slots", default="", help="Optional two-clause placement 's1-e1,s2-e2' to preserve dramatic pause")
    ap.add_argument("--subtitle", default="", help="Optional replacement bottom hard-subtitle text")
    ap.add_argument("--sub-start", type=float, default=0.0)
    ap.add_argument("--sub-end", type=float, default=0.0)
    ap.add_argument("--font", default="/Users/lin/Library/Fonts/NotoSansCJKsc-Medium.otf")
    ap.add_argument("--font-size", type=int, default=46)
    ap.add_argument("--sub-cx", type=int, default=360)
    ap.add_argument("--sub-cy", type=int, default=893)
    ap.add_argument("--ssh-pass", default=os.environ.get("VOICE_SWAP_SSH_PASS", ""), help="Password for GPU host (or set VOICE_SWAP_SSH_PASS)")
    ap.add_argument("--bastion-host", default=DEFAULT_BASTION_HOST)
    ap.add_argument("--bastion-port", default=DEFAULT_BASTION_PORT)
    ap.add_argument("--bastion-key", default=DEFAULT_BASTION_KEY)
    ap.add_argument("--gpu-host", default=DEFAULT_GPU_HOST)
    args = ap.parse_args()

    if not args.ssh_pass:
        raise SystemExit("Please provide GPU server password via --ssh-pass or VOICE_SWAP_SSH_PASS env var.")

    proxy = build_proxy_cmd(args.bastion_host, args.bastion_port, args.bastion_key)
    ref_segs = [tuple(map(float, p.split("-"))) for p in args.ref_segments.split(",") if p.strip()]

    with tempfile.TemporaryDirectory(prefix="voice_swap_") as td:
        orig_wav = os.path.join(td, "orig.wav")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", args.input, "-vn",
             "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", orig_wav],
            check=True,
        )

        # 1. Upload orig.wav to 6000D, separate stems via stemsep (:9202), synthesize via selected TTS model
        remote_py = os.path.join(td, "remote_job.py")
        job_cfg = {
            "model": args.model,
            "text": args.text,
            "ref_segs": ref_segs,
            "ref_text": args.ref_text,
            "emo_seg": [float(x) for x in args.emo_segment.split("-")] if args.emo_segment else None,
            "emo_alpha": args.emo_alpha,
        }
        with open(remote_py, "w", encoding="utf-8") as f:
            f.write(f"""#!/usr/bin/env python3
import base64, json, os, subprocess, urllib.request
CFG = {json.dumps(job_cfg, ensure_ascii=False)}
W = {json.dumps(DEFAULT_REMOTE_WORK)}
os.makedirs(W, exist_ok=True)
orig = os.path.join(W, "orig.wav")
voc = os.path.join(W, "vocals.wav")
bgm = os.path.join(W, "no_vocals.wav")
subprocess.run(["curl", "-sSf", "-X", "POST", "http://127.0.0.1:9202/separate?stem=vocals", "-F", f"file=@{{orig}}", "-o", voc], check=True)
subprocess.run(["curl", "-sSf", "-X", "POST", "http://127.0.0.1:9202/separate?stem=no_vocals", "-F", f"file=@{{orig}}", "-o", bgm], check=True)

parts = []
sil = os.path.join(W, "sil.wav")
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.22", "-acodec", "pcm_s16le", sil], check=True)
for idx, (s, e) in enumerate(CFG["ref_segs"]):
    p = os.path.join(W, f"ref_{{idx}}.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", voc, "-af", f"highpass=f=65,atrim=start={{s}}:end={{e}},asetpts=PTS-STARTPTS", "-ar", "24000", "-ac", "1", "-acodec", "pcm_s16le", p], check=True)
    if idx > 0:
        parts.append(sil)
    parts.append(p)
ref_wav = os.path.join(W, "ref_concat.wav")
cmd = ["ffmpeg", "-v", "error", "-y"]
for p in parts:
    cmd += ["-i", p]
cmd += ["-filter_complex", "".join(f"[{{i}}:a]" for i in range(len(parts))) + f"concat=n={{len(parts)}}:v=0:a=1[a]", "-map", "[a]", "-ar", "24000", "-ac", "1", "-acodec", "pcm_s16le", ref_wav]
subprocess.run(cmd, check=True)

def to_url(path):
    with open(path, "rb") as fp:
        return "data:audio/wav;base64," + base64.b64encode(fp.read()).decode("ascii")

if CFG["model"] == "qwen3":
    url = "http://127.0.0.1:9201/v1/audio/speech"
    payload = {{
        "model": "qwen3-tts-clone", "input": CFG["text"], "task_type": "Base", "language": "Chinese",
        "ref_audio": to_url(ref_wav), "ref_text": CFG["ref_text"], "x_vector_only_mode": not bool(CFG["ref_text"]),
        "response_format": "wav", "watermarking": False,
    }}
else:
    url = "http://127.0.0.1:9210/v1/audio/speech"
    payload = {{"model": "indextts2.5", "input": CFG["text"], "ref_audio": to_url(ref_wav), "speed": 1.0, "response_format": "wav"}}
    if CFG["emo_seg"]:
        s, e = CFG["emo_seg"]
        emo_wav = os.path.join(W, "emo.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", voc, "-af", f"highpass=f=65,atrim=start={{s}}:end={{e}},asetpts=PTS-STARTPTS", "-ar", "24000", "-ac", "1", "-acodec", "pcm_s16le", emo_wav], check=True)
        payload["extra_params"] = {{"emo_audio": to_url(emo_wav), "emo_alpha": CFG["emo_alpha"]}}

req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={{"Content-Type": "application/json"}})
with urllib.request.urlopen(req, timeout=120) as resp:
    with open(os.path.join(W, "tts_raw.wav"), "wb") as fp:
        fp.write(resp.read())
print("REMOTE_DONE")
""")

        run_expect_ssh_or_scp(
            ["ssh", "-o", "StrictHostKeyChecking=no", "-o", proxy, args.gpu_host, f"mkdir -p {shlex.quote(DEFAULT_REMOTE_WORK)}"],
            args.ssh_pass,
        )
        run_expect_ssh_or_scp(
            ["scp", "-o", "StrictHostKeyChecking=no", "-o", proxy, orig_wav, remote_py, f"{args.gpu_host}:{DEFAULT_REMOTE_WORK}/"],
            args.ssh_pass,
        )
        run_expect_ssh_or_scp(
            ["ssh", "-o", "StrictHostKeyChecking=no", "-o", proxy, args.gpu_host, f"python3 {DEFAULT_REMOTE_WORK}/remote_job.py"],
            args.ssh_pass,
        )
        run_expect_ssh_or_scp(
            ["scp", "-o", "StrictHostKeyChecking=no", "-o", proxy,
             f"{args.gpu_host}:{DEFAULT_REMOTE_WORK}/vocals.wav",
             f"{args.gpu_host}:{DEFAULT_REMOTE_WORK}/no_vocals.wav",
             f"{args.gpu_host}:{DEFAULT_REMOTE_WORK}/tts_raw.wav",
             td + "/"],
            args.ssh_pass,
        )

        # 2. Local acoustic texture matching & BGM remix
        v_st, sr = read_wav_float(os.path.join(td, "vocals.wav"))
        b_st, _ = read_wav_float(os.path.join(td, "no_vocals.wav"))
        v_mono = v_st.mean(axis=1)
        ref_concat = np.concatenate([v_mono[int(s * sr):int(e * sr)] for s, e in ref_segs])
        ref_freqs, ref_db = estimate_spectrum(ref_concat, sr)

        tts_44k = os.path.join(td, "tts_44k.wav")
        resample_wav(os.path.join(td, "tts_raw.wav"), tts_44k, sr=sr, ac=1)
        tts_mono, _ = read_wav_float(tts_44k)
        tts_mono = tts_mono[:, 0]

        orig_target_rms = active_rms_db(v_mono[int(args.replace_start * sr):int(args.replace_end * sr)])
        edited_v = v_st.copy()
        n_total = len(edited_v)
        fade_n = int(sr * 0.03)
        orig_seg = v_st[int(args.replace_start * sr):int(args.replace_end * sr)]
        l_r = float(np.sqrt(np.mean(orig_seg[:, 0] ** 2))) + 1e-7
        r_r = float(np.sqrt(np.mean(orig_seg[:, 1] ** 2))) + 1e-7
        mid_r = 0.5 * (l_r + r_r)
        l_gain, r_gain = l_r / mid_r, r_r / mid_r

        def place_clause(clear_s, clear_e, place_s, clip_mono, max_dur):
            dur = len(clip_mono) / sr
            if dur > max_dur:
                t_in, t_out = os.path.join(td, "_c_in.wav"), os.path.join(td, "_c_out.wav")
                write_wav_float(t_in, clip_mono, sr)
                resample_wav(t_in, t_out, sr=sr, ac=1, atempo=dur / max_dur)
                clip_mono = read_wav_float(t_out)[0][:, 0]
            proc = match_vocal_texture(clip_mono, ref_freqs, ref_db, sr, target_rms_db=orig_target_rms)
            i0, i1 = max(0, int(clear_s * sr)), min(n_total, int(clear_e * sr))
            m = np.ones(n_total, dtype=np.float32)
            m[i0:i1] = 0.0
            if i0 >= fade_n:
                m[i0 - fade_n:i0] = 0.5 * (1.0 + np.cos(np.linspace(0, math.pi, fade_n)))
            if i1 + fade_n <= n_total:
                m[i1:i1 + fade_n] = 0.5 * (1.0 - np.cos(np.linspace(0, math.pi, fade_n)))
            edited_v[:] *= m[:, None]
            cf = min(int(sr * 0.012), len(proc) // 4)
            if cf > 1:
                proc[:cf] *= np.linspace(0.0, 1.0, cf)
                proc[-cf:] *= np.linspace(1.0, 0.0, cf)
            p0 = max(0, int(place_s * sr))
            p1 = min(n_total, p0 + len(proc))
            edited_v[p0:p1, 0] += proc[:p1 - p0] * l_gain
            edited_v[p0:p1, 1] += proc[:p1 - p0] * r_gain

        if args.pause_slots:
            slots = [tuple(map(float, p.split("-"))) for p in args.pause_slots.split(",")]
            c1, c2 = split_two_clauses(tts_mono, sr)
            place_clause(slots[0][0] - 0.06, slots[0][1] + 0.06, slots[0][0], c1, slots[0][1] - slots[0][0])
            place_clause(slots[1][0] - 0.06, slots[1][1] + 0.06, slots[1][0], c2, slots[1][1] - slots[1][0])
        else:
            tr = trim_silence(tts_mono, sr)
            place_clause(args.replace_start, args.replace_end, args.replace_start, tr, args.replace_end - args.replace_start)

        mix = edited_v + b_st[:n_total]
        peak = float(np.max(np.abs(mix)))
        if peak > 0.92:
            mix = np.tanh(mix / 0.92) * 0.92
        mixed_wav = os.path.join(td, "mixed.wav")
        write_wav_float(mixed_wav, mix, sr)

        # 3. Mux final video (with or without subtitle replacement)
        if args.subtitle:
            replace_subtitle_and_mux(
                args.input, mixed_wav, args.output,
                args.subtitle, args.sub_start, args.sub_end,
                args.font, args.font_size, args.sub_cx, args.sub_cy, 3,
            )
        else:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", args.input, "-i", mixed_wav,
                 "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                 "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", "-shortest", args.output],
                check=True,
            )
        print(f"SUCCESS -> {args.output}")


if __name__ == "__main__":
    main()
