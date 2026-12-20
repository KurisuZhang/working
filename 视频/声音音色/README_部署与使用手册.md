# 影视音色质感克隆与台词替换 — 部署与使用手册

本手册沉淀了基于 **NVIDIA RTX 6000D 服务器（`10.157.64.50`）** 的端到端影视台词替换流水线，涵盖**服务端常驻部署、三大音频服务 API、单句/全剧本复用脚本、声学质感精修原理**以及**实测避坑经验**，可直接照手册复现或二次创作新剧本。

---

## 一、系统架构与资产总览

### 1.1 端到端处理链路

```mermaid
flowchart LR
    A["原片无配乐视频\n(提取纯净演员声纹与情绪)"] --> D["6000D 语音克隆\nIndexTTS-2.5 (:9210)\nQwen3-TTS (:9201)"]
    B["模板视频\n(含紧凑剪辑与配乐)"] --> C["6000D 音轨分离\nstemsep HTDemucs (:9202)"]
    C --> C1["vocals.wav\n纯人声轨"]
    C --> C2["no_vocals.wav\n无损原 BGM"]
    D --> E["本地声学质感匹配\n1/3倍频程EQ + 高频滚降\n软压缩 + 5%早反射 + RMS对齐"]
    C1 --> E
    E --> F["毫秒级卡点替换\n保留原声台词与笑声"]
    C2 --> F
    F --> G["视觉重绘封装\n顶部双行标题 + 全片同步硬字幕"]
```

### 1.2 本地工作区文件（`/Users/lin/Desktop/换声音/`）

| 文件 / 目录 | 作用 |
|---|---|
| `README_部署与使用手册.md` | 本文档 |
| `voice_swap_cli.py` | **单句/单段替换 CLI**（支持 `qwen3` / `indextts2.5`、保留原视频流或局部换硬字幕） |
| `multi_role_dub.py` | **全剧本多角色重配 CLI**（JSON 驱动，支持双角色独立参考、逐句 `emo_audio`、换顶部标题与全片硬字幕） |
| `script_ai_catl.json` | 完整剧本配置模板（`AI vs 芯片 → 宁德时代`），下次做新剧本直接复制修改 |
| `模板视频.mp4` | 带配乐与紧凑剪辑的 720×1280 模板底片 |
| `原视频.mp4` | 无配乐电影原声素材（用于提取最纯净的演员声纹与同镜头情绪参考） |
| `candidates/` | 第一轮模型对比干声与上下文混音试听样本 |

### 1.3 6000D 服务器服务与资源地图（`10.157.64.50`）

登录方式：先跳板机 `sshyd`（`nd@211.143.159.218:8224`，密钥 `~/.ssh/bastion_ed251030`），再登录内网 `nd@10.157.64.50`。

| 服务名 / 容器 | 端口 | GPU | 模型 | 作用与特点 |
|---|---|---|---|---|
| `stemsep` | `0.0.0.0:9202` | CPU (12线程) | `htdemucs` (44.1kHz) | 高洁净度人声 / BGM 分离（句间底噪可达 `-65 dB`） |
| `tts-clone` | `127.0.0.1:9201` (桥接 `19201`) | GPU 7 | `Qwen3-TTS-12Hz-1.7B-Base` | ICL 零样本克隆（需传 `ref_audio` + 精确 `ref_text`），音色基频极稳 |
| **`indextts25-voiceswap`** | **`0.0.0.0:9210`** | **GPU 2** | **`IndexTTS-2.5`** | **本次常驻部署**，支持原生 `speed` + 独立 `emo_audio` 情绪迁移，影视角色沙哑质感与粤语腔调还原极佳 |

> **安全边界提醒**：服务器上同时运行着 `h3-video-rs`、`h3-image-rs`、`ComfyUI`、`showtime` 等线上业务（占用端口 `9182–9202`、`18000`）。严禁随意修改 `/data` 目录或停止其他容器；本套语音流程全部隔离在 `/home/nd/voice_swap/` 与端口 `9210`。

---

## 二、6000D 服务端部署与运维指南（IndexTTS-2.5 离线常驻）

> 当前 `indextts25-voiceswap` 已经配置 `--restart unless-stopped` 常驻在线。若未来需要在新机器重装或重建镜像，按以下 3 步完全离线完成（无需访问 `huggingface.co`）。

### 2.1 离线固化中文文本规范化依赖

`vllm/vllm-omni:v0.34.0` 原生已包含 `IndexTTS-2.5` 推理代码与 OpenAI TTS 适配器，但缺少中文文本规范化包 `WeTextProcessing` 与 `pynini`。从离线 wheel 仓库 `/data2/models/TTS/offline/wheels/` 补装并预编译中文 FST 后提交为本地镜像 `indextts25-voiceswap:0.34.0`：

```bash
docker rm -f indextts25-builder >/dev/null 2>&1 || true
docker run --name indextts25-builder \
  -v /data2/models/TTS/offline/wheels:/wheels:ro \
  --entrypoint bash \
  vllm/vllm-omni:v0.34.0 -c '
    pip install --no-index --find-links /wheels WeTextProcessing
    python3 -c "from tn.chinese.normalizer import Normalizer; print(Normalizer().normalize(\"宁德时代，对我很重要。\"))"
  '
docker commit --change 'ENTRYPOINT []' indextts25-builder indextts25-voiceswap:0.34.0
docker rm -f indextts25-builder
```

### 2.2 RTX 6000D 显存隔离配置

文件位置：`/home/nd/voice_swap/indextts2_5_6000d.yaml`

> **关键点**：原 A10（24GB）配置里显存占比为 `0.40 + 0.30`，但 RTX 6000D 单卡为 **85.6 GB** 且 GPU 2 上已有其他扩散服务占用约 21.6 GB。因此必须调低比例为 **`0.15 + 0.12`**（约 23 GB，实测叠加后 GPU 2 总占约 36 GB，仍留近 49 GB 安全余量），同时将 `diffusion_steps` 从 25 提到 **35** 以增强影视人声细节。

```yaml
async_chunk: false
trust_remote_code: true
pipeline: indextts2_5
connectors:
  connector_of_shared_memory:
    name: SharedMemoryConnector
    extra:
      codec_streaming: false
      connector_get_sleep_s: 0.01
      connector_get_max_wait_first_chunk: 5000
      connector_get_max_wait: 500
stages:
  - stage_id: 0
    max_num_seqs: 4
    attention_backend: TRITON_ATTN
    gpu_memory_utilization: 0.15
    enable_prefix_caching: false
    enable_chunked_prefill: false
    skip_tokenizer_init: true
    async_scheduling: true
    max_num_batched_tokens: 2560
    max_model_len: 2560
    devices: "0"
    output_connectors:
      to_stage_1: connector_of_shared_memory
    hf_overrides:
      use_gpt_latent: false
    default_sampling_params:
      temperature: 0.8
      top_p: 0.8
      top_k: 30
      max_tokens: 1500
      repetition_penalty: 10.0
      stop_token_ids: [8193]
      detokenize: false
  - stage_id: 1
    max_num_seqs: 4
    gpu_memory_utilization: 0.12
    enable_prefix_caching: false
    skip_tokenizer_init: true
    enforce_eager: true
    async_scheduling: true
    max_num_batched_tokens: 8192
    max_model_len: 32768
    devices: "0"
    input_connectors:
      from_stage_0: connector_of_shared_memory
    hf_overrides:
      use_gpt_latent: false
      diffusion_steps: 35
      s2mel_dit_bf16: true
      s2mel_cfm_batch_size: 4
      inference_cfg_rate: 0.7
      s2mel_dit_cuda_graph: false
      s2mel_dit_torch_compile: false
      s2mel_dit_torch_compile_mode: default
      s2mel_vocoder_torch_compile: false
    default_sampling_params:
      temperature: 0.0
      max_tokens: 32767
```

### 2.3 启动与日常运维命令

```bash
# 启动常驻容器（注意必须保留 --entrypoint ""，防止继承构建阶段的 bash 入口）
mkdir -p /home/nd/voice_swap/hf_home
docker rm -f indextts25-voiceswap >/dev/null 2>&1 || true
docker run -d \
  --name indextts25-voiceswap \
  --restart unless-stopped \
  --init \
  --entrypoint "" \
  --runtime=nvidia \
  -e NVIDIA_VISIBLE_DEVICES=2 \
  -e HF_HUB_OFFLINE=1 \
  -e HF_HOME=/hf_home \
  -e PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True \
  --ipc host \
  --shm-size 16g \
  -p 0.0.0.0:9210:9210 \
  -v /data2/models/TTS/models/IndexTTS-2.5:/models/IndexTTS-2.5:ro \
  -v /home/nd/voice_swap/indextts2_5_6000d.yaml:/cfg/indextts2_5_6000d.yaml:ro \
  -v /home/nd/voice_swap/hf_home:/hf_home \
  indextts25-voiceswap:0.34.0 \
  vllm serve /models/IndexTTS-2.5 \
    --omni --trust-remote-code \
    --served-model-name indextts2.5 \
    --host 0.0.0.0 --port 9210 \
    --deploy-config /cfg/indextts2_5_6000d.yaml

# 健康检查（冷启动约 60 秒后返回 HTTP 200）
curl -s http://127.0.0.1:9210/health
curl -s http://127.0.0.1:9210/v1/models
docker logs --tail 50 indextts25-voiceswap
nvidia-smi --query-gpu=index,memory.used,memory.free --format=csv,noheader -i 2
```

---

## 三、三大音频服务 API 速查（在 6000D 上调用）

### 3.1 `stemsep`（`:9202`）人声与配乐分离

```bash
# 仅提取纯人声
curl -sSf -X POST "http://127.0.0.1:9202/separate?stem=vocals" \
  -F "file=@orig_audio.wav" -o vocals.wav

# 仅提取纯 BGM（去人声）
curl -sSf -X POST "http://127.0.0.1:9202/separate?stem=no_vocals" \
  -F "file=@orig_audio.wav" -o no_vocals.wav
```

### 3.2 `IndexTTS-2.5`（`:9210`）零样本音色 + 情绪参考克隆

```python
import base64, json, urllib.request

def wav_url(path):
    return "data:audio/wav;base64," + base64.b64encode(open(path, "rb").read()).decode()

payload = {
    "model": "indextts2.5",
    "input": "宁德时代。对我很重要。",
    "ref_audio": wav_url("jw_ref_all.wav"),   # 建议 4~10s 纯净无配乐单人声
    "speed": 0.96,                            # 原生语速控制（0.8~1.2 自然）
    "response_format": "wav",
    "extra_params": {
        "emo_audio": wav_url("jw_end.wav"),   # 可选：同镜头原片情绪参考（须 >= 1.2s）
        "emo_alpha": 0.65,                    # 情绪迁移强度（常用 0.55~0.80）
        "use_random": False                   # 设为 True 可多次抽卡挑最佳气口
    }
}
req = urllib.request.Request(
    "http://127.0.0.1:9210/v1/audio/speech",
    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
open("out.wav", "wb").write(urllib.request.urlopen(req, timeout=120).read())
```

### 3.3 `Qwen3-TTS-12Hz-1.7B-Base`（`:9201`）ICL 零样本克隆

```python
payload = {
    "model": "qwen3-tts-clone",
    "input": "宁德时代，对我很重要。",
    "task_type": "Base",
    "language": "Chinese",
    "ref_audio": wav_url("ref_main.wav"),
    "ref_text": "你说芯片是卖得贵重要，还是卖得多重要。贵和多，对我都不重要。",  # 精确逐字文本
    "x_vector_only_mode": False,   # False 开启完整 ICL 上下文克隆，质感远优于 True
    "response_format": "wav",
    "watermarking": False          # 显式关闭水印防音质劣化
}
```

---

## 四、本地复用教程（两种日常工作流）

### 前置本地环境要求（macOS）
- `ffmpeg` / `ffprobe`（Homebrew）、`expect`（macOS 自带）
- Python 3 + `numpy` + `Pillow`
- 中文字体：`/Users/lin/Library/Fonts/NotoSansCJKsc-{Black,Medium,Regular}.otf`
- 通过环境变量传递 6000D 登录密码（不要硬编码到脚本）：
  ```bash
  export VOICE_SWAP_SSH_PASS='<6000D服务器密码>'
  ```

### 场景 A：只替换某一段台词（`voice_swap_cli.py`）

适合保留整片其他内容、只改动某几秒台词和对应硬字幕：

```bash
cd /Users/lin/Desktop/换声音

python3 voice_swap_cli.py \
  --input 模板视频.mp4 \
  --output 模板视频_新台词.mp4 \
  --model indextts2.5 \
  --ref-segments "0.22-3.76,12.68-15.45,21.32-24.06" \
  --ref-text "你说芯片是卖得贵重要，还是卖得多重要。贵和多，对我都不重要。按时回款，对我很重要。" \
  --emo-segment "21.32-24.06" --emo-alpha 0.65 \
  --text "宁德时代，对我很重要。" \
  --replace-start 21.30 --replace-end 24.10 \
  --pause-slots "21.30-22.34,23.08-24.08" \
  --subtitle "宁德时代对我很重要" --sub-start 21.28 --sub-end 24.15
```

- 切换模型：把 `--model indextts2.5` 改为 `--model qwen3` 即可对比两套模型；
- 若只需要换声音、不动画面：去掉 `--subtitle` 参数即自动走 `-c:v copy` 无损直通。

### 场景 B：替换整套多角色剧本 + 改顶部标题 + 重绘全片字幕（`multi_role_dub.py`）

1. 复制 [script_ai_catl.json](file:///Users/lin/Desktop/换声音/script_ai_catl.json) 为新文件（如 `script_new.json`）；
2. 按需修改：
   - `top_title.line1` / `line2`：顶部双行大标题；
   - `lines[*].text`：各角色的替换台词（支持单句、双分句带停顿 `split_two_clauses`、以及超短句上下文切片 `take_first_clause`）；
   - `subtitles`：全片底部硬字幕 `[开始秒, 结束秒, "文本"]`；
   - `output_video`：输出路径。
3. 一键执行：
   ```bash
   cd /Users/lin/Desktop/换声音
   python3 multi_role_dub.py --config script_new.json --work-dir ./work_new
   ```
   - 加上 `--audio-only` 可先仅导出 `work_new/final_mix.wav` 和每句原始干声 `work_new/out/line_*.wav` 试听微调，满意后再去掉 `--audio-only` 渲染最终 MP4。

---

## 五、音色质感调优与实战避坑指南

### 5.1 提升“音色质感”的 5 个关键技巧
1. **优先用无配乐原片做参考音频**：从无 BGM 的 `原视频.mp4` 切出纯净演员声音（65Hz 高通去风声 + `loudnorm=I=-16`），比从带配乐的二创视频分离后克隆，质感提升一个量级且绝无金属底噪。
2. **善用 `IndexTTS-2.5` 的同镜头 `emo_audio`**：将原片同一镜头的原话（如“我？”对应“AI？”、“没有你，对我很重要”对应“宁德时代，对我很重要”）作为 `emo_audio`（`emo_alpha=0.55~0.75`），能把演员原本的叹气、停顿重心、反问扬调精准迁移过来。
3. **超短句（2–4 字）必须用“上下文载句切片法”**：直接合成 `"AI？"` 或 `"宁德时代"` 容易出现音调漂移或拖出多余音节。正确做法是合成完整载句（如 `"AI？不会吧？"`、`"宁德时代。对我很重要。"`），再自动按能量谷值切出前半段。
4. **中英混读与连读防吞字**：
   - 遇到英文缩写如 `"AI"`，可同时测 `"AI"` 与空格隔开的 `"A I"`，实测 `"A I"` 在部分长句里发音更稳；
   - 类似 `"AI和芯片"` 务必保留 `"和"` 字并试听确认不吞字。
5. **声学质感后处理（防止“贴纸感”）**：
   - TTS 原始输出是干、亮的 24kHz 录音棚感单声道，直接塞进电影剪辑会显得“飘在画面上”；
   - 本流程对每个角色**独立建立目标频谱曲线**，做 1/3 倍频程平滑 FIR EQ（限幅 ±5.5 dB 防振铃）+ 10.5kHz 以上滚降匹配原片 AAC 带宽 + 软拐点电影对白压缩 + 5% 低通早反射空间感 + 精确 RMS 对齐，才能与保留原声（如“再想想”“那谁重要”）无缝融合。

### 5.2 工程避坑备忘录
- **切镜前必须留 50–100ms 收尾余量**：例如本片第 1 镜在 `3.833s` 切镜、第 9 镜在 `24.167s` 切镜，配音应分别在 `3.80s` 和 `24.10s` 前收尾，且语速微调尽量控制在 `0.90x–1.15x` 以免损伤真实音色。
- **`IndexTTS-2.5` 的 `emo_audio` 最短时长限制**：服务端校验参考音频必须 ≥ 1 秒；遇到原片短句（如 0.8s 的“我？”），用 `ffmpeg -af apad=whole_dur=1.4` 末尾补静音即可合法传入。
- **`docker commit` 入口点陷阱**：临时容器若用 `--entrypoint bash` 安装离线 wheel，`docker commit` 后需在 `docker run` 时显式加 `--entrypoint ""`，否则会变成 `bash vllm serve` 报错。
- **跳板机连接频控**：`211.143.159.218:8224` 连续秒级新建 SSH 连接会触发 `Connection reset by peer`，传输多文件应先打包成单个 `tar.gz`，两次 `ssh`/`scp` 之间 `sleep 3`。

---

## 六、成品质量验收清单

每次产出新视频后建议按以下 4 项做快速终检：

```bash
# 1. 检查分辨率、帧率、总帧数、时长与编码
ffprobe -v error -show_format -show_streams 输出视频.mp4

# 2. 检查全片响度与真峰值（推荐综合响度 -10.5 ~ -12.5 LUFS，True Peak <= -1.0 dBFS 无削波）
ffmpeg -i 输出视频.mp4 -af ebur128=peak=true -f null - 2>&1 | tail -n 15
```

- **听检**：确认保留原声与克隆台词之间无响度突变、无底噪突变、无句间残留杂音（如呼吸/爆音）、英文缩写与关键名词读音准确、BGM 渐强与结尾笑声完整无损；
- **视检**：抽查关键台词切入/切出帧，确认顶部标题居中无裁切、底部硬字幕无残影且与语音卡点一致。
