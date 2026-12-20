# MiniMax-H3 拉幕视频工作流使用文档（User Guide）

> 面向内容制作者、算法工程师与产品团队的端到端标准作业手册（SOP）。
> 覆盖 **V2 16:9 横屏 Guided-Ref2VA 主流程（推荐）**、**V1 9:16 竖屏兼容流程** 以及 **ComfyUI 可视化工作流**。

---

## 1. 核心设计理念与目录结构

为彻底解决传统视频替换中“人物变形失真、画面太小、原模板画框残留、竖屏硬裁 16:9 变形”四大痛点，V2 工作流采用 **6 阶段分步可审核流水线**：

1. **`prep`**：探测音频模板视频，提取 48kHz 原声轨道。
2. **`target`**：支持两种目标图模式——`expand_16x9`（调用 `MiniMax-H3-Image` 将图片微扩至 `2720×1536` 并清除角落水印），或 **`direct_16x9_crop`（V2.1 新增，推荐用于含清晰品牌字样/实拍建筑的真图）**，按 `crop_box` 无损居中裁切至 16:9，避免 AI 重绘导致小字模糊或主体偏移。
3. **`characters`**：基于每位人物的 **真实照片**，调用 `MiniMax-H3-Image` 生成：
   - **`face_closeup.png`**（`2048×2048` 1:1 高清面部特写）
   - **`turnaround_4views.png`**（`2720×1536` 前/左/右/后全身四视图）
   - 自动智能谷值切片为 4 张独立单人图（`front` / `left` / `right` / `back`），避免模型把四视图拼贴误认为四个人。
4. **`keyframes`**：基于已审定的 16:9 目标画与双人多视图资产（同时注入真实正脸基准照），合成 **3 张像素级机位锁定的 16:9 黄金构图关键帧（`2720×1536`）**：
   - `keyframe_start_16x9.png`（`frame 0`：闭幕状态，16:9 巨幅金框与红丝绒幕布，前景双主角占比约 50%–75% 清晰突出）
   - `keyframe_mid_16x9.png`（`frame 84 / 3.5s`：双人发力下拉幕布至半程，露出上半部 16:9 目标画作）
   - `keyframe_end_16x9.png`（`frame -1 / 10.0s`：红幕布落于大理石地面，完整清晰揭晓 16:9 目标画作，双人微笑鼓掌）
5. **`render`**：调用 `MiniMax-H3/Ref2VA`，同时送入 **3 帧 `timeline_guides` + 9 张多视图 `input_references`**（V2.1 支持 `dual_face_views` 双重正脸锚定模式），生成 16:9 原生音画视频（先 `1024×576` 预览确认，再 `1344×768` 高清出片）。
6. **`post`**：
   - **静态画框锁定（V2.1 新增，`lock_static_frame_artwork: true`）**：约 `13 秒` 自动将高分辨率原图无损锁死于静态雕花金框内部（实测揭晓后画内帧间均值差异仅 `0.048`，彻底消除视频扩散模型导致的画内呼吸感、抖动与品牌小字模糊），同时通过深绯红丝绒抠像 + 边界滞回肤色手部保护完整保留飘落红幕布、幕布软阴影与主角伸入画框边缘的拉幕/鼓掌双手。
   - **双音轨封装**：秒级无损封装 `template` 原版 BGM 欢呼鼓点版 + `native` H3 原生立体声版，并自动完成 `ffprobe` 与全帧零错解码验证。

### 项目目录规范（服务端 `/data/curtain-workflow/`，本地同步于 `curtain-workflow/`）
```text
curtain-workflow/
├── run_pipeline.py                  # 主流水线 CLI 入口
├── lib/
│   ├── h3_image_client.py           # MiniMax-H3-Image HTTP 客户端（支持 1–16 图编辑）
│   ├── h3_video_client.py           # MiniMax-H3 Ref2VA 客户端（支持 timeline_guides + 9 图参考 + res_multistep）
│   ├── media.py                     # 音视频处理、四视图智能切片、审图拼板、双音轨封装
│   └── prompt_builder.py            # V2 16:9 与 V1 9:16 参数化结构化 Prompt 构建器
├── jobs/
│   ├── musk_jensen_mofang_16x9.yaml      # V2.1 16:9 推荐配置（马斯克正脸强化 + 魔方居中 + 画框静态锁定）
│   ├── musk_jensen_datacenter_16x9.yaml  # V2 16:9 示例配置（马斯克 + 黄仁勋 + 数据中心）
│   ├── musk_jensen_datacenter.yaml       # V1 9:16 竖屏兼容配置
│   └── template_16x9.yaml                # 新项目通用空白模板
├── scripts/
│   ├── new_job.py                   # 一键创建新复用项目的脚手架脚本
│   ├── fetch_real_refs.py           # Wikimedia Commons 高清公开真实照片检索下载工具
│   ├── health_check.sh              # 服务与 GPU 巡检脚本
│   └── download_ref2va_fast.py      # 模型断点续传下载脚本
├── comfyui/
│   ├── MiniMax_H3_Curtain_Unveiling_16x9_Mofang.json        # V2.1 16:9 魔方双正脸 ComfyUI 工作流
│   ├── MiniMax_H3_Curtain_Unveiling_16x9_GuidedRef2VA.json  # V2 16:9 通用 ComfyUI 工作流
│   └── MiniMax_H3_Curtain_Unveiling_Ref2VA.json             # V1 9:16 ComfyUI 工作流
├── inputs/
│   ├── 模板.mp4                      # 音频参考 / V1 模板视频
│   ├── 图片.webp                     # 目标展示原图
│   └── characters/                  # 按人物存放真实参考照
└── runs/<job_name>/                 # 每次运行的完整可追溯产物（01_prep ~ 04_final）
```

---

## 2. 快速复用 SOP：5 步制作一个全新的 16:9 拉幕揭晓视频

### 第 1 步：一键创建新任务脚手架
```bash
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/scripts/new_job.py \
  --job-name chip_launch_2026 \
  --target-image /data/curtain-workflow/inputs/new_chip.png \
  --subject-desc "a sleek metallic next-generation AI supercomputer rack on a clean architectural stage" \
  --left-name "Alice Chen" \
  --right-name "Bob Wang"
```
脚本会自动生成 `/data/curtain-workflow/jobs/chip_launch_2026.yaml` 并创建人物照片目录。

### 第 2 步：准备真实参考照（决定人脸与身材还原度的最关键一步）
将每位人物的 **2–3 张真实高清照片**放入对应目录（或用 `fetch_real_refs.py` 检索公开名人照）：
```bash
# 示例：为公开名人检索 Wikimedia Commons 真实高清照
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/scripts/fetch_real_refs.py \
  --query '"Tim Cook" 2024 portrait' \
  --out-dir /data/curtain-workflow/inputs/characters/tim_cook \
  --top-k 3
```
**选图黄金标准**：
- **1 张正脸高清近照**：光线柔和、无墨镜遮挡、分辨率 ≥ `800×800`、**画面中只有该人物 1 人**（多人合影务必先裁成单人照）。
- **1 张全身或半身站姿照**：清晰体现真实体型、肩宽和希望还原的标志性服装。
- 在 `jobs/chip_launch_2026.yaml` 中补全 `characters.{left,right}` 的 `face_desc`（含眼镜/发型等标志特征）、`physique_desc`（真实身高与体型）和 `outfit_desc`（精确到领口、拉链、裤鞋）。

### 第 3 步：生成目标图、四视图人物包与 16:9 三关键帧（并在审图门禁把关）
```bash
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/run_pipeline.py \
  --config /data/curtain-workflow/jobs/chip_launch_2026.yaml \
  --stages prep,target,characters,keyframes
```
执行耗时约 **4–5 分钟**，完成后重点审看以下两张自动生成的拼板图：
- `runs/chip_launch_2026/02_assets/review_characters_sheet.png`（核对双人人脸特写 + 前后左右全身四视图）
- `runs/chip_launch_2026/02_keyframes/review_keyframes_sheet.png`（核对 16:9 起幕 / 半程 / 揭晓三关键帧及目标画保真度）

**局部秒级微调（无需重跑前面已满意的资产）**：
```bash
# 例如：只重抽右侧人物四视图（修改 yaml 中的 right.turnaround_seed 后运行）
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/run_pipeline.py \
  --config /data/curtain-workflow/jobs/chip_launch_2026.yaml \
  --stages characters --only-side right --force

# 例如：只重抽揭晓终帧（修改 yaml 中的 keyframes_16x9.end_seed 后运行）
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/run_pipeline.py \
  --config /data/curtain-workflow/jobs/chip_launch_2026.yaml \
  --stages keyframes --only-keyframe end --force
```

### 第 4 步：先出 16:9 快速预览（`1024×576`），确认动作与五官无误
```bash
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/run_pipeline.py \
  --config /data/curtain-workflow/jobs/chip_launch_2026.yaml \
  --stages render,post \
  --profile preview_16x9 \
  --audio-mode template
```
预览成片位于：`runs/chip_launch_2026/04_final/chip_launch_2026_preview_16x9_1024x576_template_audio.mp4`。

### 第 5 步：渲染 16:9 高清成片（`1344×768`）并秒级输出双音轨版
```bash
# 渲染 HD 高清成片 + 模板原声版
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/run_pipeline.py \
  --config /data/curtain-workflow/jobs/chip_launch_2026.yaml \
  --stages render,post \
  --profile hd_16x9 \
  --audio-mode template

# 1 秒切换生成 H3 原生同步立体声音轨版（复用已渲染画面，不消耗 GPU）
/data/curtain-workflow/.venv/bin/python /data/curtain-workflow/run_pipeline.py \
  --config /data/curtain-workflow/jobs/chip_launch_2026.yaml \
  --stages post \
  --profile hd_16x9 \
  --audio-mode native
```

---

## 3. CLI 参数与 YAML 核心配置速查

### 3.1 `run_pipeline.py` 常用命令行参数
| 参数 | 说明 | 示例 |
|---|---|---|
| `--config` | 任务 YAML 路径（必填） | `--config jobs/musk_jensen_datacenter_16x9.yaml` |
| `--stages` | 指定执行阶段（逗号分隔） | `prep,target,characters,keyframes,render,post` |
| `--stop-after` | 执行完指定阶段后自动暂停（用于审图门禁） | `--stop-after keyframes` |
| `--only-side` | `characters` 阶段仅重跑左或右角色 | `--only-side right --force` |
| `--only-keyframe` | `keyframes` 阶段仅重跑单个关键帧 | `--only-keyframe mid --force` |
| `--profile` | 渲染档位覆盖 | `preview_16x9` / `hd_16x9` / `preview` / `hd` |
| `--audio-mode` | 音轨模式覆盖 | `template`（模板原声） / `native`（H3 原生音效） |
| `--seed` | 覆盖视频随机种子（换一套动作细节） | `--seed 20261208` |
| `--force` | 强制重新生成所选阶段（忽略本地缓存） | `--force` |

### 3.2 YAML 关键调优字段
- `pipeline_mode`：`guided_16x9`（V2 横屏主流程，支持 16:9 幕布与放大人物占比）或 `template_9x16`（V1 竖屏模板替换）。
- `target_image.mode`：
  - `direct_16x9_crop`（实拍产品/建筑/含 Logo 推荐）：配合 `crop_box: [x1, y1, x2, y2]` 无损居中裁切至 16:9，确保主体严格居中、文字零变形。
  - `expand_16x9`：调用 `MiniMax-H3-Image` 智能扩图至 16:9 并自动去水印。
- `scene_16x9.character_prominence_desc`：控制人物在 16:9 画面中的显著占比（默认前景大中全景，约 48%–54%+ 画面高度）。
- `keyframes_16x9.mid_frame_index`：控制幕布拉开至一半的时间点（24fps 下 `84` = 3.5 秒，可调至 `72` = 3.0 秒加快拉幕节奏）。
- `keyframes_16x9.end_frame_index`：控制完全揭晓锚点帧（`-1` 为尾帧；若希望幕布更早落地并留出更长鼓掌停顿，可设为 `156` = 6.5 秒）。
- `video_render.character_ref_mode`：
  - `dual_face_views`（V2.1 推荐）：9 图参考中为左右两位主角各分配 **1 张定妆特写 + 1 张真实正脸基准照 + 1 张正面全身 + 1 张侧面全身**（共 1 目标图 + 4 左 + 4 右），最大化锁定正脸还原度，避免大笑或微仰角导致的面容漂移。
  - `split_views`：9 图参考（1 目标图 + 每人特写/前/侧/背四视图），适合需要大幅转身背影动作的场景。
  - `turnaround_sheet`：5 图参考（1 目标图 + 双人四视图合图 + 双人特写），注意力计算略快。
- `postprocess.lock_static_frame_artwork`（V2.1 新增）：
  - 设为 `true` 时，自动在 Stage `post` 将高分辨率原图（支持独立 `static_artwork_crop_box` 精确匹配金框内纵横比）以零像素抖动方式锁定至金框内部（可通过归一化坐标 `static_frame_bbox: [x1, y1, x2, y2]` 或自动红幕检测确定内框），同时保留红幕布垂落、幕布边缘阴影与人物鼓掌手部遮挡。

---

## 4. ComfyUI 可视化工作流使用指南

1. **建立本地 SSH 端口转发**：
   ```bash
   ssh -i ~/.ssh/bastion_ed251030 -p 8224 -L 8188:10.157.64.50:8188 nd@211.143.159.218
   ```
2. 浏览器打开 `http://127.0.0.1:8188`，点击左侧 **Workflows**：
   - 加载 **`MiniMax_H3_Curtain_Unveiling_16x9_Mofang.json`**（V2.1 16:9 魔方双正脸锚定工作流，21 节点 / 19 连线）
   - 或加载 **`MiniMax_H3_Curtain_Unveiling_16x9_GuidedRef2VA.json`**（V2 16:9 数据中心通用工作流）
   - 或加载 **`MiniMax_H3_Curtain_Unveiling_Ref2VA.json`**（V1 9:16 竖屏工作流）
3. 界面中节点 `1–9` 对应 9 张多视图参考图，节点 `10–12` 对应 3 张 16:9 时间轴关键帧（经节点 `14–16` `VLLMOmniMiniMaxH3Guide` 级联锚定 `frame 0 / 84 / -1`），点击右上角 **Queue** 即可开始生成，结果自动保存至 `/data/comfyui-docker/output/curtain_unveiling_16x9/`。
4. 若需对 ComfyUI 生成的视频启用 **画框内原图 100% 静态锁定** 并无损合入 `模板.mp4` 原版音轨，运行一次 CLI `--stages post --audio-mode template --force`（约 13 秒，0 GPU 占用）即可完成。
