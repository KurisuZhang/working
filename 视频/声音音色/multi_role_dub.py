#!/usr/bin/env python3
"""
Config-driven Multi-Role Voice Cloning, Acoustic Texture Matching & Video Remake CLI.

Supports:
  - Separating vocals/BGM of the template video via 6000D `stemsep` (:9202)
  - Extracting pure multi-speaker references & shot-level `emo_audio` from a clean source movie
  - Synthesizing each dialogue line via `indextts2.5` (:9210) or `qwen3` (:9201)
  - Per-speaker acoustic texture matching (1/3-octave FIR EQ, HF roll-off, film compression, subtle ambience, RMS match)
  - Precision multi-clause pause alignment & BGM remixing (protecting retained original lines & laughter)
  - Sleek cinema framing with custom 2-line gradient top title & full synced bottom subtitles

Usage:
  export VOICE_SWAP_SSH_PASS='<your-gpu-host-password>'
  python3 multi_role_dub.py --config script_ai_catl.json
  # Optional: skip video render and only export raw TTS candidates + mixed WAV for audition:
  python3 multi_role_dub.py --config script_ai_catl.json --work-dir ./run_out --audio-only
"""
import argparse
import json
import math
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
import time
import wave
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter

DEFAULT_BASTION_HOST = "nd@211.143.159.218"
DEFAULT_BASTION_PORT = "8224"
DEFAULT_BASTION_KEY = os.path.expanduser("~/.ssh/bastion_ed251030")
DEFAULT_GPU_HOST = "nd@10.157.64.50"
DEFAULT_REMOTE_WORK = "/home/nd/voice_swap/multi_role_tmp"


def build_proxy(host, port, key):
    return (
        f"ProxyCommand=ssh -i {key} -o IdentitiesOnly=yes "
        f"-o PreferredAuthentications=publickey -o ControlMaster=no "
        f"-o ControlPath=none -o StrictHostKeyChecking=no "
        f"-p {port} -W %h:%p {host}"
    )


def expect_run(args, password, timeout=240):
    quoted = " ".join("{" + str(a) + "}" for a in args)
    script = (
        f"set timeout {timeout}\n"
        f"log_user 1\n"
        f"spawn {quoted}\n"
        f"expect {{\n"
        f'    -re "(?i)password:" {{\n'
        f'        send "{password}\\r"\n'
        f"        exp_continue\n"
        f"    }}\n"
        f"    eof\n"
        f"}}\n"
        f"lassign [wait] pid spawnid os_err status\n"
        f"exit $status\n"
    )
    res = subprocess.run(["expect"], input=script, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Remote expect command failed with exit {res.returncode}")


def read_wav(path):
    with wave.open(path, "rb") as w:
        sr, ch, sw, nf = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(nf)
    assert sw == 2, f"Expected PCM16 WAV: {path}"
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32).reshape(nf, ch) / 32768.0, sr


def write_wav(path, arr, sr):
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


def active_rms_db(x):
    mask = np.abs(x) > (float(np.max(np.abs(x))) * 0.08 + 1e-6)
    return 20.0 * math.log10(float(np.sqrt(np.mean(x[mask] ** 2))) + 1e-7) if np.any(mask) else -12.0


def trim_edges(x, sr, rel=0.04, pad_l=0.015, pad_r=0.025):
    hop, win = int(sr * 0.005), int(sr * 0.015)
    thresh = float(np.max(np.abs(x))) * rel + 1e-7
    hits = [i for i in range(0, max(1, len(x) - win), hop) if float(np.sqrt(np.mean(x[i:i + win] ** 2))) > thresh]
    if not hits:
        return x
    return x[max(0, hits[0] - int(sr * pad_l)):min(len(x), hits[-1] + win + int(sr * pad_r))]


def detect_spans(mono, sr, thresh_db=-34.0, min_gap_s=0.08, min_dur_s=0.18):
    hop, win = int(sr * 0.01), int(sr * 0.025)
    rms_db = [20.0 * math.log10(max(float(np.sqrt(np.mean(mono[i:i + win] ** 2))), 1e-7))
              for i in range(0, max(1, len(mono) - win), hop)]
    if not rms_db:
        return []
    pk = max(rms_db)
    thr = max(thresh_db, pk - 26.0)
    spans, in_s, s0 = [], False, 0.0
    for idx, db in enumerate(rms_db):
        t = idx * hop / sr
        if db > thr and not in_s:
            in_s, s0 = True, t
        elif db <= thr - 4.0 and in_s:
            in_s = False
            spans.append((s0, t + win / sr))
    if in_s:
        spans.append((s0, len(mono) / sr))
    merged = []
    for s, e in spans:
        if merged and s - merged[-1][1] < min_gap_s:
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return [(max(0.0, s - 0.015), min(len(mono) / sr, e + 0.025)) for s, e in merged if e - s >= min_dur_s]


def split_valley(mono, sr, lo=0.30, hi=0.65):
    n, w = len(mono), int(sr * 0.06)
    best_i, best_e = n // 2, 1e9
    for i in range(int(n * lo), int(n * hi), int(sr * 0.008)):
        e = float(np.mean(mono[i:i + w] ** 2))
        if e < best_e:
            best_e, best_i = e, i
    return trim_edges(mono[:best_i], sr), trim_edges(mono[best_i:], sr)


def estimate_spectrum(mono, sr, n_fft=2048, hop=512):
    win = np.hanning(n_fft).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    thr = float(np.sqrt(np.mean(mono ** 2))) * 0.35 + 1e-7
    specs = [np.abs(np.fft.rfft(mono[i:i + n_fft] * win)) + 1e-7
             for i in range(0, len(mono) - n_fft, hop)
             if float(np.sqrt(np.mean(mono[i:i + n_fft] ** 2))) >= thr]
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


def match_texture(cand_mono, ref_freqs, ref_db, sr, target_rms_db, eq_strength=0.68, reverb_wet=0.05):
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

    w_env = int(sr * 0.015)
    env = np.sqrt(np.convolve(eq_sig ** 2, np.ones(w_env, dtype=np.float32) / w_env, mode="same") + 1e-10)
    comp = eq_sig * (np.maximum(env / (10.0 ** (-16.0 / 20.0)), 1.0) ** (1.0 / 1.8 - 1.0))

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


def fit_tempo(mono, sr, max_s, tag, work_dir):
    dur = len(mono) / sr
    if dur <= max_s:
        return mono, 1.0
    t = max(0.88, min(1.18, dur / max_s))
    ti, to = os.path.join(work_dir, f"_ti_{tag}.wav"), os.path.join(work_dir, f"_to_{tag}.wav")
    write_wav(ti, mono, sr)
    resample_wav(ti, to, sr=sr, ac=1, atempo=t)
    return read_wav(to)[0][:, 0], t


def draw_gradient_italic(base_im, text, font_path, size, cx, cy, top_rgb, bot_rgb, stroke_w=7, shear=-0.10):
    font = ImageFont.truetype(font_path, size)
    cw, ch = 720, 160
    st = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    ImageDraw.Draw(st).text((cw // 2, ch // 2), text, font=font, fill=(0, 0, 0, 255), stroke_width=stroke_w, stroke_fill=(0, 0, 0, 255), anchor="mm")
    fm = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(fm).text((cw // 2, ch // 2), text, font=font, fill=255, anchor="mm")
    arr = np.array(fm)
    ys = np.where(arr > 10)[0]
    y0, y1 = int(ys.min()), int(ys.max())
    grad = np.zeros((ch, cw, 4), dtype=np.uint8)
    for y in range(ch):
        t = float(np.clip((y - y0) / max(y1 - y0, 1), 0.0, 1.0))
        for c in range(3):
            grad[y, :, c] = int(top_rgb[c] * (1.0 - t) + bot_rgb[c] * t)
    grad[:, :, 3] = arr
    comb = Image.alpha_composite(st, Image.fromarray(grad, "RGBA"))
    comb = comb.transform((cw, ch), Image.Transform.AFFINE, (1, -shear, shear * (ch / 2), 0, 1, 0), resample=Image.Resampling.BICUBIC)
    sh = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    sh.paste((0, 0, 0, 185), mask=comb.split()[3].filter(ImageFilter.GaussianBlur(5)))
    base_im.alpha_composite(sh, (cx - cw // 2 + 3, cy - ch // 2 + 5))
    base_im.alpha_composite(comb, (cx - cw // 2, cy - ch // 2))


def render_video(cfg, mix_wav, out_video):
    W, H, FPS = 720, 1280, 30.0
    crop_y0, crop_y1 = cfg.get("film_crop_y", [438, 842])
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    top_glow = np.exp(-(((xx - 360) / 320) ** 2 + ((yy - 270) / 160) ** 2)) * 28.0
    bot_glow = np.exp(-(((xx - 360) / 360) ** 2 + ((yy - 960) / 180) ** 2)) * 18.0
    bg = np.zeros((H, W, 3), dtype=np.float32)
    bg[:, :, 0] = 8 + top_glow * 1.05 + bot_glow * 0.90
    bg[:, :, 1] = 9 + top_glow * 0.95 + bot_glow * 0.95
    bg[:, :, 2] = 14 + top_glow * 0.70 + bot_glow * 1.15

    canvas = Image.fromarray(np.clip(bg, 0, 255).astype(np.uint8)).convert("RGBA")
    tt = cfg.get("top_title", {})
    black_font = cfg.get("title_font", "/Users/lin/Library/Fonts/NotoSansCJKsc-Black.otf")
    if tt.get("line1"):
        draw_gradient_italic(canvas, tt["line1"], black_font, 74, 360, 232, (255, 224, 64), (255, 168, 24))
    if tt.get("line2"):
        draw_gradient_italic(canvas, tt["line2"], black_font, 62, 360, 326, (255, 255, 240), (255, 232, 130))
    if tt.get("disclaimer"):
        df = ImageFont.truetype(cfg.get("disclaimer_font", "/Users/lin/Library/Fonts/NotoSansCJKsc-Regular.otf"), 26)
        ImageDraw.Draw(canvas).text((360, 1135), tt["disclaimer"], font=df, fill=(210, 210, 215, 235), anchor="mm")
    base_rgb = np.array(canvas.convert("RGB"), dtype=np.uint8)

    sub_font = ImageFont.truetype(cfg.get("subtitle_font", "/Users/lin/Library/Fonts/NotoSansCJKsc-Medium.otf"), 46)
    schedule = cfg.get("subtitles", [])
    sub_bars = {}
    for _, _, txt in schedule:
        if txt not in sub_bars:
            b = Image.fromarray(base_rgb[crop_y1:H].copy()).convert("RGBA")
            ImageDraw.Draw(b).text((360, 895 - crop_y1), txt, font=sub_font, fill=(255, 255, 255, 255), stroke_width=3, stroke_fill=(0, 0, 0, 255), anchor="mm")
            sub_bars[txt] = np.array(b.convert("RGB"), dtype=np.uint8)

    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-i", cfg["template_video"], "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
    enc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", "30", "-i", "-",
         "-i", mix_wav, "-map", "0:v:0", "-map", "1:a:0",
         "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", "-shortest", out_video],
        stdin=subprocess.PIPE,
    )
    frame_bytes = W * H * 3
    out_f = np.empty((H, W, 3), dtype=np.uint8)
    out_f[0:crop_y0] = base_rgb[0:crop_y0]
    empty_bot = base_rgb[crop_y1:H]
    idx = 0
    while True:
        buf = dec.stdout.read(frame_bytes)
        if len(buf) < frame_bytes:
            break
        t = idx / FPS
        src = np.frombuffer(buf, dtype=np.uint8).reshape(H, W, 3)
        out_f[crop_y0:crop_y1] = src[crop_y0:crop_y1]
        cur = next((txt for s, e, txt in schedule if s <= t <= e), None)
        out_f[crop_y1:H] = sub_bars[cur] if cur else empty_bot
        enc.stdin.write(out_f.tobytes())
        idx += 1
    dec.stdout.close()
    enc.stdin.close()
    dec.wait()
    if enc.wait() != 0:
        raise RuntimeError("ffmpeg encode failed")
    print(f"RENDERED -> {out_video} ({idx} frames)")


def main():
    ap = argparse.ArgumentParser(description="Multi-role voice cloning & full video script remake pipeline")
    ap.add_argument("--config", required=True, help="Path to JSON script config (e.g. script_ai_catl.json)")
    ap.add_argument("--output", default="", help="Override output video path")
    ap.add_argument("--work-dir", default="", help="Optional directory to keep intermediate stems & candidates")
    ap.add_argument("--audio-only", action="store_true", help="Only export mixed WAV without video render")
    ap.add_argument("--ssh-pass", default=os.environ.get("VOICE_SWAP_SSH_PASS", ""), help="GPU host SSH password (or VOICE_SWAP_SSH_PASS)")
    ap.add_argument("--bastion-host", default=DEFAULT_BASTION_HOST)
    ap.add_argument("--bastion-port", default=DEFAULT_BASTION_PORT)
    ap.add_argument("--bastion-key", default=DEFAULT_BASTION_KEY)
    ap.add_argument("--gpu-host", default=DEFAULT_GPU_HOST)
    args = ap.parse_args()

    if not args.ssh_pass:
        raise SystemExit("Set VOICE_SWAP_SSH_PASS or pass --ssh-pass.")

    with open(args.config, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    out_video = args.output or cfg["output_video"]
    proxy = build_proxy(args.bastion_host, args.bastion_port, args.bastion_key)

    tmp_obj = None
    if args.work_dir:
        wd = os.path.abspath(args.work_dir)
        os.makedirs(wd, exist_ok=True)
    else:
        tmp_obj = tempfile.TemporaryDirectory(prefix="multi_dub_")
        wd = tmp_obj.name

    try:
        # 1. Extract lossless WAVs locally (template audio + clean reference movie audio)
        tpl_wav = os.path.join(wd, "template_audio.wav")
        ref_wav = os.path.join(wd, "ref_movie_audio.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", cfg["template_video"], "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", tpl_wav], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", cfg["ref_source_video"], "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", ref_wav], check=True)

        # Build speaker ref WAVs & per-line emo WAVs locally (24kHz mono loudnorm -16 LUFS)
        refs_dir = os.path.join(wd, "refs")
        os.makedirs(refs_dir, exist_ok=True)
        sil = os.path.join(refs_dir, "_sil.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.25", "-acodec", "pcm_s16le", sil], check=True)

        for spk, scfg in cfg["speakers"].items():
            parts = []
            for k, (s, e) in enumerate(scfg["ref_segments"]):
                p = os.path.join(refs_dir, f"{spk}_{k}.wav")
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", ref_wav, "-af", f"highpass=f=65,atrim=start={s}:end={e},asetpts=PTS-STARTPTS,loudnorm=I=-16:TP=-2:LRA=9", "-ar", "24000", "-ac", "1", "-acodec", "pcm_s16le", p], check=True)
                if k > 0:
                    parts.append(sil)
                parts.append(p)
            cmd = ["ffmpeg", "-v", "error", "-y"]
            for p in parts:
                cmd += ["-i", p]
            cmd += ["-filter_complex", "".join(f"[{i}:a]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[a]", "-map", "[a]", "-ar", "24000", "-ac", "1", "-acodec", "pcm_s16le", os.path.join(refs_dir, f"spk_{spk}.wav")]
            subprocess.run(cmd, check=True)

        for line in cfg["lines"]:
            if line.get("emo_segment"):
                s, e = line["emo_segment"]
                ep = os.path.join(refs_dir, f"emo_{line['id']}.wav")
                # Pad to >= 1.3s to satisfy IndexTTS-2.5 min reference length
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", ref_wav, "-af", f"highpass=f=65,atrim=start={s}:end={e},asetpts=PTS-STARTPTS,loudnorm=I=-16:TP=-2:LRA=9,apad=whole_dur=1.4", "-ar", "24000", "-ac", "1", "-acodec", "pcm_s16le", ep], check=True)

        # 2. Bundle template_audio.wav + refs + remote_run.py into single tar.gz (1 hop upload, avoids bastion rate limit)
        remote_py = os.path.join(wd, "remote_run.py")
        with open(remote_py, "w", encoding="utf-8") as f:
            f.write(f"""#!/usr/bin/env python3
import base64, json, os, subprocess, urllib.request
CFG = {json.dumps(cfg, ensure_ascii=False)}
W = {json.dumps(DEFAULT_REMOTE_WORK)}
os.makedirs(os.path.join(W, "out"), exist_ok=True)
tpl = os.path.join(W, "template_audio.wav")
subprocess.run(["curl", "-sSf", "-X", "POST", "http://127.0.0.1:9202/separate?stem=vocals", "-F", f"file=@{{tpl}}", "-o", os.path.join(W, "out/vocals.wav")], check=True)
subprocess.run(["curl", "-sSf", "-X", "POST", "http://127.0.0.1:9202/separate?stem=no_vocals", "-F", f"file=@{{tpl}}", "-o", os.path.join(W, "out/no_vocals.wav")], check=True)

def to_url(p):
    with open(p, "rb") as fp:
        return "data:audio/wav;base64," + base64.b64encode(fp.read()).decode("ascii")

for line in CFG["lines"]:
    lid = line["id"]
    spk = line["speaker"]
    ref_url = to_url(os.path.join(W, "refs", f"spk_{{spk}}.wav"))
    if line.get("model", "indextts2.5") == "qwen3":
        url = "http://127.0.0.1:9201/v1/audio/speech"
        rt = CFG["speakers"][spk].get("ref_text", "")
        payload = {{"model": "qwen3-tts-clone", "input": line["text"], "task_type": "Base", "language": "Chinese", "ref_audio": ref_url, "ref_text": rt, "x_vector_only_mode": not bool(rt), "response_format": "wav", "watermarking": False}}
    else:
        url = "http://127.0.0.1:9210/v1/audio/speech"
        payload = {{"model": "indextts2.5", "input": line["text"], "ref_audio": ref_url, "speed": line.get("speed", 1.0), "response_format": "wav"}}
        emo_p = os.path.join(W, "refs", f"emo_{{lid}}.wav")
        if os.path.exists(emo_p):
            payload["extra_params"] = {{"emo_audio": to_url(emo_p), "emo_alpha": line.get("emo_alpha", 0.7)}}
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={{"Content-Type": "application/json"}})
    with urllib.request.urlopen(req, timeout=120) as resp:
        with open(os.path.join(W, "out", f"line_{{lid}}.wav"), "wb") as fp:
            fp.write(resp.read())
    print("SYNTH_OK", lid)
""")

        up_tar = os.path.join(wd, "upload.tar.gz")
        with tarfile.open(up_tar, "w:gz") as tf:
            tf.add(tpl_wav, arcname="template_audio.wav")
            tf.add(remote_py, arcname="remote_run.py")
            tf.add(refs_dir, arcname="refs")

        expect_run(["scp", "-o", "StrictHostKeyChecking=no", "-o", proxy, up_tar, f"{args.gpu_host}:/home/nd/voice_swap/multi_up.tar.gz"], args.ssh_pass)
        time.sleep(3)
        remote_cmd = (
            f"rm -rf {shlex.quote(DEFAULT_REMOTE_WORK)} && mkdir -p {shlex.quote(DEFAULT_REMOTE_WORK)} && "
            f"tar -xzf /home/nd/voice_swap/multi_up.tar.gz -C {shlex.quote(DEFAULT_REMOTE_WORK)} && "
            f"python3 {shlex.quote(DEFAULT_REMOTE_WORK)}/remote_run.py && "
            f"tar -czf /home/nd/voice_swap/multi_out.tar.gz -C {shlex.quote(DEFAULT_REMOTE_WORK)} out"
        )
        expect_run(["ssh", "-o", "StrictHostKeyChecking=no", "-o", proxy, args.gpu_host, remote_cmd], args.ssh_pass)
        time.sleep(3)
        down_tar = os.path.join(wd, "download.tar.gz")
        expect_run(["scp", "-o", "StrictHostKeyChecking=no", "-o", proxy, f"{args.gpu_host}:/home/nd/voice_swap/multi_out.tar.gz", down_tar], args.ssh_pass)
        with tarfile.open(down_tar, "r:gz") as tf:
            tf.extractall(wd)

        # 3. Local per-speaker acoustic texture matching & precision BGM remix
        out_dir = os.path.join(wd, "out")
        v_st, sr = read_wav(os.path.join(out_dir, "vocals.wav"))
        b_st, _ = read_wav(os.path.join(out_dir, "no_vocals.wav"))
        v_mono = v_st.mean(axis=1)

        spk_specs = {}
        for spk, scfg in cfg["speakers"].items():
            seg_arr = np.concatenate([v_mono[int(s * sr):int(e * sr)] for s, e in scfg["template_match_segments"]])
            spk_specs[spk] = (*estimate_spectrum(seg_arr, sr), scfg.get("eq_strength", 0.68))

        edited_v = v_st.copy()
        n_total = len(edited_v)
        fade_n = int(sr * 0.03)
        orig_l = float(np.sqrt(np.mean(v_st[:, 0] ** 2))) + 1e-7
        orig_r = float(np.sqrt(np.mean(v_st[:, 1] ** 2))) + 1e-7
        mid_lr = 0.5 * (orig_l + orig_r)
        l_gain, r_gain = orig_l / mid_lr, orig_r / mid_lr

        def place_one(clear_s, clear_e, place_s, clip_mono):
            i0, i1 = max(0, int(clear_s * sr)), min(n_total, int(clear_e * sr))
            m = np.ones(n_total, dtype=np.float32)
            m[i0:i1] = 0.0
            if i0 >= fade_n:
                m[i0 - fade_n:i0] = 0.5 * (1.0 + np.cos(np.linspace(0, math.pi, fade_n)))
            if i1 + fade_n <= n_total:
                m[i1:i1 + fade_n] = 0.5 * (1.0 - np.cos(np.linspace(0, math.pi, fade_n)))
            edited_v[:] *= m[:, None]
            cf = min(int(sr * 0.012), len(clip_mono) // 4)
            c = clip_mono.copy()
            if cf > 1:
                c[:cf] *= np.linspace(0.0, 1.0, cf)
                c[-cf:] *= np.linspace(1.0, 0.0, cf)
            p0 = max(0, int(place_s * sr))
            p1 = min(n_total, p0 + len(c))
            edited_v[p0:p1, 0] += c[:p1 - p0] * l_gain
            edited_v[p0:p1, 1] += c[:p1 - p0] * r_gain

        for line in cfg["lines"]:
            lid = line["id"]
            rf, rdb, eq_s = spk_specs[line["speaker"]]
            rs_p = os.path.join(wd, f"rs_{lid}.wav")
            resample_wav(os.path.join(out_dir, f"line_{lid}.wav"), rs_p, sr=sr, ac=1)
            mono = read_wav(rs_p)[0][:, 0]
            rs0, rs1 = line["rms_ref_range"]
            target_rms = active_rms_db(v_mono[int(rs0 * sr):int(rs1 * sr)])

            if line.get("take_first_clause"):
                sp = detect_spans(mono, sr)
                if len(sp) >= 2:
                    cut_e = min(sp[0][1] + 0.02, 0.5 * (sp[0][1] + sp[1][0]))
                    mono = trim_edges(mono[int(max(0, sp[0][0] - 0.01) * sr):int(cut_e * sr)], sr)
                else:
                    mono, _ = split_valley(trim_edges(mono, sr), sr, 0.25, 0.60)
                mono, _ = fit_tempo(mono, sr, line["max_dur"], lid, wd)
                tex = match_texture(mono, rf, rdb, sr, target_rms, eq_strength=eq_s)
                place_one(line["clear_range"][0], line["clear_range"][1], line["place_start"], tex)
            elif line.get("split_two_clauses"):
                sc = line["split_two_clauses"]
                lo, hi = sc.get("valley_window", [0.30, 0.65])
                p1, p2 = split_valley(trim_edges(mono, sr), sr, lo, hi)
                p1, _ = fit_tempo(p1, sr, sc["max_durs"][0], f"{lid}_1", wd)
                p2, _ = fit_tempo(p2, sr, sc["max_durs"][1], f"{lid}_2", wd)
                t1 = match_texture(p1, rf, rdb, sr, target_rms, eq_strength=eq_s)
                t2 = match_texture(p2, rf, rdb, sr, target_rms, eq_strength=eq_s)
                s1 = sc["place_starts"][0]
                s2 = sc["place_starts"][1]
                if sc.get("min_pause"):
                    s2 = max(s2, s1 + len(t1) / sr + sc["min_pause"])
                place_one(sc["clear_ranges"][0][0], sc["clear_ranges"][0][1], s1, t1)
                place_one(sc["clear_ranges"][1][0], sc["clear_ranges"][1][1], s2, t2)
            else:
                mono = trim_edges(mono, sr)
                mono, _ = fit_tempo(mono, sr, line["max_dur"], lid, wd)
                tex = match_texture(mono, rf, rdb, sr, target_rms, eq_strength=eq_s)
                place_one(line["clear_range"][0], line["clear_range"][1], line["place_start"], tex)

        mix = edited_v + b_st[:n_total]
        pk = float(np.max(np.abs(mix)))
        if pk > 0.92:
            mix = np.tanh(mix / 0.92) * 0.92
        mix_wav = os.path.join(wd, "final_mix.wav")
        write_wav(mix_wav, mix, sr)
        print("MIX_SAVED ->", mix_wav)

        if not args.audio_only:
            render_video(cfg, mix_wav, out_video)
    finally:
        if tmp_obj is not None:
            tmp_obj.cleanup()


if __name__ == "__main__":
    main()
