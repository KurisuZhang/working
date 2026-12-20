# MiniMax-H3 视频生成平台运维文档（Operations & Troubleshooting Guide）

> 覆盖 8 × NVIDIA RTX 6000D（`10.157.64.50`）生产推理栈日常巡检、服务管理、性能与显存基线、故障排查及备份回滚。

---

## 1. 日常巡检与健康监控

### 1.1 一键巡检脚本
```bash
bash /data/curtain-workflow/scripts/health_check.sh
```
正常输出判定标准：
1. **磁盘水位**：
   - `/` 使用率 `< 35%`（告警阈值 `> 70%`）
   - `/data` 使用率 `< 80%`（单次 10s HD 任务产生约 60–120 MB 中间文件）
   - `Docker RootDir` 必须为 `/data/var/lib/docker`（严禁出现 `/var/lib/docker`）
2. **GPU 隔离基线**：
   - `GPU 0, 1, 2, 3`（NUMA 0）：必须为 **`0 MiB`**（若有进程误占，立即排查是否误启了旧服务 `comfyui-gpu0` 或 `h3-video-int8`）
   - `GPU 4, 5`（NUMA 1）：`h3-video-ref2va` 空闲常驻约 `30–35 GiB/卡`，渲染峰值 `42–60 GiB/卡`
   - `GPU 6, 7`（NUMA 1）：`h3-image` 空闲常驻约 `48.2 GiB/卡`，推理峰值约 `52 GiB/卡`
3. **三端服务探活**：
   - `H3-Ref2VA (:8000)` → `['MiniMax-H3']`
   - `H3-Image  (:8002)` → `['MiniMax-H3-Image']`
   - `ComfyUI   (:8188)` → `OK (GenerateVideo=True, H3Guide=True, GenerateImage=True)`

### 1.2 实时监控命令
```bash
# 每 5 秒刷新 GPU 利用率、显存、温度与功耗
watch -n 5 'nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv'

# 查看活跃容器与资源占用
sudo docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'

# 确认系统服务状态
systemctl status h3-video-ref2va.service h3-image.service docker.service containerd.service --no-pager
```

---

## 2. 服务生命周期与日志管理

### 2.1 启停与平滑重启
```bash
# 重启视频推理服务（加载模型约 2–3 分钟，期间 :8000 不可用）
sudo systemctl restart h3-video-ref2va.service

# 重启图像推理服务（加载模型约 1.5–2 分钟）
sudo systemctl restart h3-image.service

# 重启 CPU-only ComfyUI（秒级恢复，0 显存影响）
sudo docker restart comfyui-api

# 紧急释放 GPU 4–7 显存（例如全机 8 卡需临时挪作其他训练）
sudo systemctl stop h3-video-ref2va.service h3-image.service
# 恢复业务
sudo systemctl start h3-image.service h3-video-ref2va.service
```

### 2.2 日志查看与排查
```bash
# 查看 Ref2VA 实时推理日志（可观察去噪步数、显存峰值、请求报错）
sudo docker logs -f --tail 100 h3-video-ref2va

# 查看 H3-Image 实时推理日志
sudo docker logs -f --tail 100 h3-image

# 查看 ComfyUI 日志
sudo docker logs -f --tail 100 comfyui-api

# 查看 systemd 托管启动失败原因
sudo journalctl -u h3-video-ref2va.service -n 100 --no-pager
sudo journalctl -u h3-image.service -n 100 --no-pager
```

---

## 3. 性能与显存容量实测基线（RTX 6000D · 2+2 NUMA 1）

| 任务类型 | 分辨率 / 帧率 | 参考输入 | 步数 / 采样器 / 质量 | 单卡显存峰值 | 端到端实测耗时 |
|---|---|---|---|---|---|
| `H3-Image` 单图编辑（目标图延展去水印） | `2720×1536` | 1 张图 | 6 步（蒸馏固定） | ~50 GiB | `~11.5 s` |
| `H3-Image` 多图编辑（人脸特写 / 四视图 / 关键帧） | `2048²` / `2720×1536` | 2–6 张图 | 6 步（蒸馏固定） | ~52 GiB | `25–81 s` |
| `H3-Ref2VA` V1 9:16 预览（Cache-DiT） | `576×1024 @ 24fps` (10s) | 3 图 + 1 视频 | 25 步 · `euler` · `high` | `42.1 GiB` | `11.7 min` (`702.7 s`) |
| `H3-Ref2VA` V1 9:16 高清（Cache-DiT） | `768×1344 @ 24fps` (10s) | 3 图 + 1 视频 | 35 步 · `euler` · `high` | `49.5 GiB` | `33.0 min` (`1977.8 s`) |
| `H3-Ref2VA` V2 16:9 预览（Guided-Ref2VA） | `1024×576 @ 24fps` (10s) | 9 图 + 3 关键帧 Guides | 24 步 · `res_multistep` · `lossless` | `36.1–37.5 GiB` | `9.4–9.5 min` (`566.6–571.5 s`) |
| `H3-Ref2VA` V2 16:9 高清（Guided-Ref2VA） | `1344×768 @ 24fps` (10s) | 9 图 + 3 关键帧 Guides | 30 步 · `res_multistep` · `lossless` | `39.4 GiB`（PyTorch 峰值 38.1 GB） | `26.7–27.0 min` (`1600.3–1617.8 s`) |
| `Stage post` 静态画框锁定 + 双音轨封装（CPU） | `1344×768 @ 24fps` (243 帧) | 高清原图 + HD 成片 | OpenCV 绯红幕抠像 + 滞回肤色手部保护 + CRF 15 H.264 | `0 MiB`（纯 CPU） | `12.9 s`（切音轨 `0.73 s`） |

---

## 4. 存储维护与临时文件清理

```bash
# 检查 /data 各核心目录容量分布
du -sh /data/var/lib/docker /data/var/lib/containerd /data/models/* /data/curtain-workflow/runs/* /data/tmp 2>/dev/null

# 清理超过 3 天的临时上传缓存与日志（切勿在渲染进行中删除 /data/tmp/h3ref_*）
find /data/tmp -maxdepth 1 -mtime +3 -name "*.tar.gz" -o -name "*.log" | xargs -r rm -f

# 定期清理悬空 Docker 构建缓存（不影响正在运行的镜像）
sudo docker image prune -f
```

---

## 5. 常见故障排查手册（Troubleshooting Playbook）

### 问题 1：Blackwell SM120 启动或推理报 FlashAttention / Illegal Memory Access
- **根因**：RTX 6000D（SM120）不兼容旧版 FlashAttention kernel。
- **解决**：确认 `/etc/systemd/system/h3-video-ref2va.service` 包含 `--diffusion-attention-backend CUDNN_ATTN`。

### 问题 2：`h3-video-ref2va` 启动报错 `did not resolve to a registered Omni pipeline` 或找不到 `text_encoder`
- **根因**：启动路径错误指向父目录 `/models/MiniMax-H3`，或未把父目录整体挂载导致相对软链 `../FL2VA/*` 断裂。
- **解决**：确认 Docker 挂载为 `-v /data/models/MiniMax-H3:/models/MiniMax-H3:ro`，启动参数为 `vllm serve /models/MiniMax-H3/Ref2VA`，且容器内检查 `sudo docker exec h3-video-ref2va ls -L /models/MiniMax-H3/Ref2VA/text_encoder` 可正常列出文件。

### 问题 3：请求 `timeline_guides` 报 HTTP 400
- **常见原因与对策**：
  1. 同时传了 `quality=high` → `timeline_guides` 必须配合 `quality=lossless`（`h3_video_client.py` 已自动强制）。
  2. 同时传了 `audio_mode=lock_source` → `timeline_guides` 与 `lock_source` 互斥，必须保持 `audio_mode=native`，再通过 Stage `post` 无损合入模板原声。
  3. 关键帧尺寸与输出 `(width, height)` 不一致 → `h3_video_client.py` 会自动 LANCZOS 缩放到精确画幅；如用 ComfyUI，确保关键帧比例为 16:9。

### 问题 4：GPU 4/5 显存飙升或 OOM
- **排查**：查看是否并发提交了多个 10 秒视频请求（`h3-video-ref2va` 建议单队列串行提交，CLI/ComfyUI 切勿同时并发大请求）。
- **处理**：停止多余客户端进程；若容器内残留僵尸进程导致显存未释放，执行 `sudo systemctl restart h3-video-ref2va.service`。

### 问题 5：ComfyUI 找不到 `VLLMOmni*` 节点或重启后自定义节点丢失
- **排查**：检查容器挂载 `sudo docker inspect comfyui-api --format '{{json .Mounts}}'`，确认 `/data/vllm-omni/apps/ComfyUI-vLLM-Omni` 正确挂载至 `/data/ComfyUI/custom_nodes/ComfyUI-vLLM-Omni`。
- **修复**：重跑 `sudo docker restart comfyui-api` 并校验 `curl -s http://127.0.0.1:8188/object_info/VLLMOmniMiniMaxH3Guide`。

### 问题 6：根分区 `/` 使用率突然升高
- **排查**：`sudo du -xhd 2 / | sort -rh | head -n 15`
- **检查重点**：确认未在 `/var/lib/docker`、`/var/lib/containerd`、`/tmp` 或 `/root/.cache` 写入大文件；确保所有临时文件与 pip/HF 缓存均落在 `/data/` 下。

---

## 6. 备份与回滚

系统改造前的原始配置已完整备份于 `/data/h3-backup/`（包含原 `daemon.json`、`containerd/config.toml`、`h3-video-int8.service`、`comfyui-gpu0.service`、`config.env`）。
- **回滚工作流代码**：本地工作区 `curtain-workflow/` 与服务端 `/data/curtain-workflow/` 双向同步；任一版本 `resolved_config.yaml` 与 `run_manifest.json` 均随单次运行保留在 `runs/<job_name>/` 中，可随时按完全相同的 Seed 复现任意历史成片。
- **切换回 V1 9:16 模式**：无需改动任何服务，直接传入 `--config /data/curtain-workflow/jobs/musk_jensen_datacenter.yaml` 即可运行 V1 竖屏流水线。
