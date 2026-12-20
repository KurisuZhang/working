# MiniMax-H3 视频生成平台部署文档（Deployment Guide）

> 适用环境：8 × NVIDIA RTX 6000D（Blackwell SM120, 85,651 MiB/卡）· 503 GiB 内存 · Ubuntu 24.04 · 宿主机 `10.157.64.50`（经跳板机 `211.143.159.218:8224` 访问）
> 架构版本：**V2（2+2 NUMA 1 隔离部署 + Docker/containerd `/data` 存储隔离 + CPU-only ComfyUI + Guided-Ref2VA 16:9 流水线）**

---

## 1. 硬件拓扑与资源规划

### 1.1 GPU 与 NUMA 亲和性分配

本机 8 张 RTX 6000D 分布于 2 个 NUMA 节点，每两张同槽 PCIe 交换机直连（`PIX`）。为避免跨 NUMA 通信降速并保留一半算力给其他业务，生产栈严格限定在 **NUMA 1（GPU 4–7）**：

| NUMA 节点 | GPU 编号 | 互联拓扑 | 分配用途 | 绑定服务 / 端口 | 显存占用（单卡） |
|---|---|---|---|---|---|
| NUMA 0 | GPU 0, 1 | PIX | **完全空闲（留作他用）** | 无 | `0 MiB` |
| NUMA 0 | GPU 2, 3 | PIX | **完全空闲（留作他用）** | 无 | `0 MiB` |
| NUMA 1 | **GPU 4, 5** | PIX | `MiniMax-H3/Ref2VA`（BF16 TP2 + Text Encoder Layer Offload） | `h3-video-ref2va.service` · `127.0.0.1:8000` | 空闲 ~34.6 GiB / 峰值 ~50 GiB |
| NUMA 1 | **GPU 6, 7** | PIX | `MiniMax-H3-Image`（BF16 TP2 常驻） | `h3-image.service` · `127.0.0.1:8002` | 常驻 ~48.2 GiB |
| Host CPU | — | — | ComfyUI 可视化编排前端（`--cpu`，不挂载 NVIDIA Runtime） | Docker `comfyui-api` · `127.0.0.1:8188` | `0 MiB` |

### 1.2 磁盘分区规划（硬性红线）

- 根分区 `/` 仅 98 GiB：**严禁**将 Docker 镜像、containerd 快照、模型权重或临时文件写入 `/var/lib/docker`、`/var/lib/containerd` 或 `/tmp`。
- 大容量数据盘 `/data`（3.5 TiB）承载全部持久化数据：
  - `/data/var/lib/docker` — Docker 数据根目录（`data-root`）
  - `/data/var/lib/containerd` — containerd 快照与镜像存储根目录
  - `/data/models/MiniMax-H3/{FL2VA,Ref2VA}` — 视频模型权重
  - `/data/models/minimax-h3-image` — 图像模型权重
  - `/data/curtain-workflow/` — V2 可复用 Python 流水线、任务配置、运行输出、文档与 `.venv`
  - `/data/h3-comfyui-docker/` 与 `/data/comfyui-docker/` — ComfyUI 镜像构建工程与用户数据卷
  - `/data/tmp/` — 所有推理上传与视频封装临时目录
  - `/data/h3-backup/` — 历史配置与旧服务备份

---

## 2. Docker 与 containerd 迁移至 `/data`

若在新机器从零部署，务必在拉取大镜像之前完成以下迁移：

### 2.1 停止容器引擎并备份原配置
```bash
sudo mkdir -p /data/h3-backup /data/var/lib/docker /data/var/lib/containerd /data/tmp
sudo cp -a /etc/docker/daemon.json /data/h3-backup/daemon.json.bak 2>/dev/null || true
sudo cp -a /etc/containerd/config.toml /data/h3-backup/containerd.config.toml.bak 2>/dev/null || true
sudo systemctl stop docker.socket docker.service containerd.service
```

### 2.2 配置 `/etc/docker/daemon.json`
```json
{
    "data-root": "/data/var/lib/docker",
    "runtimes": {
        "nvidia": {
            "args": [],
            "path": "nvidia-container-runtime"
        }
    },
    "registry-mirrors": [
        "https://docker.1panel.live",
        "https://docker.1ms.run",
        "https://docker.xuanyuan.me"
    ]
}
```

### 2.3 配置 `/etc/containerd/config.toml`
确保顶层 `root` 指向 `/data/var/lib/containerd`：
```bash
sudo sed -i 's|^root = "/var/lib/containerd"|root = "/data/var/lib/containerd"|' /etc/containerd/config.toml
# 若原配置未显式写出 root，则在文件顶部写入：root = "/data/var/lib/containerd"
```

### 2.4 迁移已有镜像并清理根盘旧目录
```bash
if [ -d /var/lib/docker ]; then
  sudo rsync -aHAX --info=progress2 /var/lib/docker/ /data/var/lib/docker/
fi
if [ -d /var/lib/containerd ]; then
  sudo rsync -aHAX --info=progress2 /var/lib/containerd/ /data/var/lib/containerd/
fi

sudo systemctl start containerd.service docker.service
# 校验生效后再删除旧目录
sudo docker info --format '{{.DockerRootDir}}'    # 预期输出：/data/var/lib/docker
sudo docker images                                # 确认 vllm/vllm-omni:v0.34.0 完好
sudo rm -rf /var/lib/docker /var/lib/containerd
df -h / /data                                     # 根分区应保持 < 30% 使用率
```

---

## 3. 模型权重部署与 Ref2VA 共享组件软链

### 3.1 权重目录结构
```text
/data/models/
├── minimax-h3-image/          # MiniMax-H3-Image (~126 GiB)
└── MiniMax-H3/
    ├── FL2VA/                 # 原有 FL2VA 完整分区（含共享组件）
    │   ├── audio_vae/
    │   ├── processor/
    │   ├── text_encoder/
    │   ├── tokenizer/
    │   ├── transformer/
    │   ├── video_vae/
    │   └── model_index.json
    └── Ref2VA/                # 增量下载 (~66.28 GiB, 节省 ~24 GiB 重复存储)
        ├── model_index.json
        ├── transformer/       # 13 个 safetensors 分片 + config.json + index.json
        ├── audio_vae    -> ../FL2VA/audio_vae
        ├── processor    -> ../FL2VA/processor
        ├── text_encoder -> ../FL2VA/text_encoder
        ├── tokenizer    -> ../FL2VA/tokenizer
        └── video_vae    -> ../FL2VA/video_vae
```

> [!IMPORTANT]
> **必须使用相对路径符号链接（`../FL2VA/<comp>`）**，切勿使用绝对路径 `/data/models/...`！因为 Docker 容器挂载点为 `-v /data/models/MiniMax-H3:/models/MiniMax-H3:ro`，只有相对软链在宿主机和容器内都能无缝解析。

### 3.2 增量断点续传下载命令（新机复现）
```bash
# 下载 Ref2VA 增量分片（6 并发断点续传 + 自动字节级校验）
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/scripts/download_ref2va_fast.py

# 建立共享组件相对软链
cd /data/models/MiniMax-H3/Ref2VA
for comp in audio_vae processor text_encoder tokenizer video_vae; do
  ln -sfn "../FL2VA/${comp}" "${comp}"
done
```

---

## 4. 推理服务部署（systemd）

> [!CAUTION]
> **Blackwell（RTX 6000D / SM120）必选参数**：
> 1. 必须指定 `--diffusion-attention-backend CUDNN_ATTN`（SM120 上 `FLASH_ATTN` 会触发 kernel 崩溃）。
> 2. 必须挂载 `/data/models/MiniMax-H3:/models/MiniMax-H3:ro` 并启动 `vllm serve /models/MiniMax-H3/Ref2VA`（不可仅挂载 `Ref2VA` 子目录，否则相对软链失效）。
> 3. 启用 `--diffusion-offload-config '{"mode":"layer","components":["text_encoder"]}'` 将 62 GiB 文本编码器按层卸载至 503 GiB 主机内存，确保双卡稳定承载 10 秒 768p 9 图 + Timeline Guides 推理。

### 4.1 `/etc/systemd/system/h3-image.service`（GPU 6,7 · 端口 `:8002`）
```ini
[Unit]
Description=MiniMax-H3-Image | BF16 | TP2 Resident | 2xRTX6000D (GPU 6,7)
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=simple
Restart=always
RestartSec=15
TimeoutStartSec=0
ExecStartPre=-/usr/bin/docker rm -f h3-image
ExecStart=/usr/bin/docker run --rm --name h3-image --init \
  --runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=6,7 \
  --ipc host --shm-size 64g \
  -v /data/models/minimax-h3-image:/models/minimax-h3-image:ro \
  -p 127.0.0.1:8002:8002 \
  -e VLLM_WORKER_MULTIPROC_METHOD=spawn \
  -e NCCL_IB_DISABLE=1 \
  -e PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True \
  vllm/vllm-omni:v0.34.0 \
  vllm serve /models/minimax-h3-image \
    --omni --trust-remote-code \
    --host 0.0.0.0 --port 8002 \
    --served-model-name "MiniMax-H3-Image" \
    --num-gpus 2 \
    --tensor-parallel-size 2 \
    --usp 1 \
    --text-encoder-tp-size 2
ExecStop=/usr/bin/docker stop -t 30 h3-image

[Install]
WantedBy=multi-user.target
```

### 4.2 `/etc/systemd/system/h3-video-ref2va.service`（GPU 4,5 · 端口 `:8000`）
```ini
[Unit]
Description=MiniMax-H3 Ref2VA | BF16 | TP2 + TE Layerwise Offload | 2xRTX6000D (GPU 4,5)
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=simple
Restart=always
RestartSec=15
TimeoutStartSec=0
ExecStartPre=-/usr/bin/docker rm -f h3-video-ref2va
ExecStart=/usr/bin/docker run --rm --name h3-video-ref2va --init \
  --runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=4,5 \
  --ipc host --shm-size 96g \
  -v /data/models/MiniMax-H3:/models/MiniMax-H3:ro \
  -p 127.0.0.1:8000:8000 \
  -e VLLM_WORKER_MULTIPROC_METHOD=spawn \
  -e VLLM_OMNI_VIDEO_SYNC_TIMEOUT=7200 \
  -e VLLM_OMNI_ASYNC_OUTPUT_TIMEOUT=3600 \
  -e VLLM_OMNI_DLO_DP_WAVE_TIMEOUT=3600 \
  -e NCCL_IB_DISABLE=1 \
  -e PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True \
  vllm/vllm-omni:v0.34.0 \
  vllm serve /models/MiniMax-H3/Ref2VA \
    --omni --trust-remote-code \
    --host 0.0.0.0 --port 8000 \
    --served-model-name "MiniMax-H3" \
    --task-type ref2va \
    --num-gpus 2 \
    --tensor-parallel-size 2 \
    --usp 1 --ring 1 \
    --text-encoder-tp-size 2 \
    --vae-patch-parallel-size 2 \
    --vae-parallel-mode tile \
    --vae-use-tiling \
    --diffusion-attention-backend CUDNN_ATTN \
    --diffusion-offload-config '{"mode":"layer","components":["text_encoder"]}'
ExecStop=/usr/bin/docker stop -t 30 h3-video-ref2va

[Install]
WantedBy=multi-user.target
```

### 4.3 启用并验证服务
```bash
# 禁用历史旧服务避免争抢 GPU
sudo systemctl disable --now h3-video-int8.service comfyui-gpu0.service 2>/dev/null || true

# 启动新 2+2 服务
sudo systemctl daemon-reload
sudo systemctl enable --now h3-image.service h3-video-ref2va.service

# 约 2–3 分钟模型加载完毕后校验
curl -s http://127.0.0.1:8002/v1/models   # 应返回 MiniMax-H3-Image
curl -s http://127.0.0.1:8000/v1/models   # 应返回 MiniMax-H3
```

---

## 5. CPU-only ComfyUI Docker 部署（零显存占用 · 端口 `:8188`）

ComfyUI 仅作为可视化编排前端，通过 HTTP 调用 `:8000` 和 `:8002`，因此**不分配任何 GPU**：

1. **镜像构建**：位于 `/data/h3-comfyui-docker/Dockerfile`，复用本机已有基础镜像 `m.daocloud.io/docker.io/pytorch/pytorch:2.11.0-cuda12.8-cudnn9-runtime` + `python3 -m venv --system-site-packages /opt/comfy-venv` 安装轻量依赖，使用 `ENTRYPOINT ["/opt/comfy-venv/bin/python", "/data/ComfyUI/main.py"]`。
2. **自定义节点挂载**：`/data/h3-comfyui-docker/config.env` 中设置 `CF_NODES_MOUNT="/data/vllm-omni/apps"`，将官方 `ComfyUI-vLLM-Omni` 插件挂载至容器内 `/data/ComfyUI/custom_nodes/ComfyUI-vLLM-Omni`。
3. **启动容器**（无 `--runtime=nvidia`，传入 `--cpu`）：
   ```bash
   sudo docker run -d --name comfyui-api --restart unless-stopped \
     --network host \
     -v /data/ComfyUI:/data/ComfyUI \
     -v /data/vllm-omni/apps/ComfyUI-vLLM-Omni:/data/ComfyUI/custom_nodes/ComfyUI-vLLM-Omni:ro \
     -v /data/comfyui-docker/input:/data/ComfyUI/input \
     -v /data/comfyui-docker/output:/data/ComfyUI/output \
     -v /data/comfyui-docker/user:/data/ComfyUI/user \
     comfyui-cpu:0.46.0 \
     --listen 0.0.0.0 --port 8188 --cpu
   ```
4. **预置工作流同步位置**：
   - `/data/comfyui-docker/user/default/workflows/MiniMax_H3_Curtain_Unveiling_16x9_GuidedRef2VA.json`（V2 16:9 主工作流）
   - `/data/comfyui-docker/user/default/workflows/MiniMax_H3_Curtain_Unveiling_Ref2VA.json`（V1 9:16 兼容工作流）

---

## 6. Python CLI 工作流环境初始化

```bash
# 1. 创建隔离虚拟环境
python3 -m venv /data/curtain-workflow/.venv
/data/curtain-workflow/.venv/bin/pip install --upgrade pip \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
/data/curtain-workflow/.venv/bin/pip install \
  pyyaml requests pillow numpy opencv-python-headless modelscope \
  -i https://pypi.tuna.tsinghua.edu.cn/simple

# 2. 验证 ffmpeg / ffprobe 可用
ffmpeg -version | head -n 1
ffprobe -version | head -n 1

# 3. 验证全套代码与健康巡检
/data/curtain-workflow/.venv/bin/python -m py_compile \
  /data/curtain-workflow/run_pipeline.py \
  /data/curtain-workflow/lib/*.py \
  /data/curtain-workflow/scripts/*.py
bash /data/curtain-workflow/scripts/health_check.sh
```

---

## 7. 本地访问与部署验收 Checklist

在本地开发机建立 SSH 隧道即可安全访问 ComfyUI（服务仅监听服务器回环/内网）：
```bash
ssh -i ~/.ssh/bastion_ed251030 -p 8224 -L 8188:10.157.64.50:8188 nd@211.143.159.218
# 浏览器打开 http://127.0.0.1:8188
```

### 部署验收标准
- [ ] `sudo docker info --format '{{.DockerRootDir}}'` 输出 `/data/var/lib/docker`，且 `/var/lib/docker` 不存在
- [ ] `df -h /` 根分区使用率 `< 30%`，`/data` 剩余空间充足
- [ ] `nvidia-smi` 确认 **GPU 0, 1, 2, 3 = `0 MiB`**，GPU 4, 5 为 `h3-video-ref2va`，GPU 6, 7 为 `h3-image`
- [ ] `bash /data/curtain-workflow/scripts/health_check.sh` 三个端点（`:8000`、`:8002`、`:8188`）全部返回正常且 `VLLMOmniMiniMaxH3Guide=True`
