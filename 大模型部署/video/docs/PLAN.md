# 八卡 RTX PRO 6000D 视频生成部署与 ComfyUI 零基础学习计划

状态：计划已经保存。本轮已实施本地部署包；用户要求先不连接服务器，远程安装与实测待执行。实施记录见 [PROGRESS.md](PROGRESS.md)。

## 一、目标、默认配置与顺序

- 8×RTX PRO 6000D，每卡84GB；Ubuntu22.04/24.04 x86_64。
- 全本地推理，联网仅下载依赖、模型与工作流；个人/团队先学习与验证。
- ComfyUI v0.42.1、Python3.12、cu130稳定版PyTorch；首次真实生成后归档完整依赖，不预先宣称浮动依赖已实测。
- 一张卡验证约5秒、24fps草稿；随后原生768p，再按1→2→4→8实例扩展。
- 顺序：环境→文生→图生→原生R2V人物参考→社区增强人物替换→质量、离线、并发验收。
- 官方H3-Context-IR和Regenerate-2K托管链路不纳入本地部署；高分辨率使用独立本地后处理，不能称为同一套官方2K链路。

## 二、安装与访问

1. 只读盘点OS/CPU架构、八卡型号/显存/驱动、拓扑、主机内存和NVMe容量。CUDA13.x驱动下限R580，仍需支持6000D的厂商验证版本。
2. 512GB—1TB RAM和2TB以上NVMe是八实例预算参考，不是已验证的最低要求；以逐级实测为准。
3. 安装路径统一`/data/video-ai`；部署包保存在服务器用户目录，例如`~/h3-deployment-kit`。
4. 使用独立Miniforge和`video-h3` Python3.12环境；固定ComfyUI v0.42.1及其前端/模板包，不单独追更新。安装脚本复用本安装路径已有环境，不更改其他Conda环境。
5. 先`pip check`与八卡BF16矩阵测试，再下载模型；矩阵通过不能代替H3量化算子的真实生成。
6. 基础权重固定`Comfy-Org/MiniMax-H3@e5eb578a89295337b8ff433a035929ce0279e0b6`，只取`config/models.json`七文件，不下载全仓库。
7. `verify-models`检查Safetensors头部与数据长度，服务器验收后再归档完整权重哈希。
8. 单进程绑定GPU0、监听127.0.0.1:8188，独立input/output/temp/user，共享models。临时目录参数传实例根，固定版本在其后追加`temp`。
9. 服务器终端运行进程；自己电脑另开终端建立`18188→服务器8188` SSH隧道；自己电脑浏览器访问`http://127.0.0.1:18188`。
10. 重连只恢复Conda并启动，不能每次重装。前台Ctrl+C会停止服务。稳定后迁移systemd，首次不一次启动八实例。

## 三、现成工作流与导入

固定官方模板commit：`7d8ed32f0bf6b8d52129976535422d6f518fe463`（v0.11.89）；对应ComfyUI v0.42.1。社区原图固定revision：`37d7d8b302ec4168ff30467c900c588db253cad9`。JSON实际下载与SHA256见`config/assets.json`。

| 学习顺序 | 原始下载资源 | 本地文件 |
|---|---|---|
| 文生视频 | [官方T2V](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/7d8ed32f0bf6b8d52129976535422d6f518fe463/templates/video_minimax_h3_t2v.json) | `workflows/upstream/01_h3_t2v.json` |
| 图生视频 | [官方I2V](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/7d8ed32f0bf6b8d52129976535422d6f518fe463/templates/video_minimax_h3_i2v.json) | `workflows/upstream/02_h3_i2v.json` |
| 人物参考基础 | [官方R2V](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/7d8ed32f0bf6b8d52129976535422d6f518fe463/templates/video_minimax_h3_r2v.json) | `workflows/upstream/03_h3_r2v.json` |
| 人物替换增强 | [BFS v1.1](https://huggingface.co/Alissonerdx/Minimax-H3-ComfyUI/resolve/37d7d8b302ec4168ff30467c900c588db253cad9/workflows/minimax_h3_character_swap_workflow_native_nodes_v1.1.json) | `workflows/upstream/04_bfs_character_swap_v1.1.json` |

JSON下载到自己电脑，在ComfyUI网页Ctrl+O（Mac Cmd+O）导入，全选后按`.`适配视图。权重放服务器，JSON不包含模型。

前三项已另存`workflows/learning/`学习副本，加入中文说明与简单提示词，原版不覆盖。人物参考副本已补`LoadVideo→GetVideoComponents→ref_videos.ref_video_0`，保留一个人物图，关闭Turbo。所有学习图尚需真实界面加载和生成验收。

社区原图依赖需要从真实JSON检查，不能凭native_nodes文件名判断。原计划的三插件列表已修正：KJNodes、VHS、H3Upscaler外还有RMBG，以及旁路注意力扩展；完整库存随包保留。关闭超分执行分支不等于原图没有对应导入依赖。

社区图需要作者CharacterSwap v1.1、配套DMD8step、FP16视频VAE、Qwen3.5 9B自动描述模型等。作者JSON和说明提供下载地址；可选二次处理、替代模型、预览模型分别对待，不能全量盲下。重新选择作者`Downloads/`等路径，配套参数整体保留。[作者配方](https://huggingface.co/Alissonerdx/Minimax-H3-ComfyUI/blob/37d7d8b302ec4168ff30467c900c588db253cad9/docs/character-swap.md)

## 四、零基础操作与质量升级

1. 认识节点、连线、工作流、权重、子图；空格拖动画布、快捷键缩放、双击空白搜索节点。初期不进入子图或修改内部连线。
2. 文生：打开T2V，确认FL2VA/专用Qwen3-VL/视频和音频VAE，填写简单单镜头提示词；16:9、0.4MP、5秒、Turbo关闭、Seed123456、普通Run、批次数1。点一次Run，等待加载→采样→解码→保存。
3. 基础步数藏在T2V/I2V子图中；保留模板默认，`turbo_steps`不是基础采样步数。
4. 查看SaveVideo预览，服务器自动保存至实例output；浏览器下载另存个人电脑。普通JSON用于继续编辑，API JSON用于批处理，MP4是视频结果。
5. 图生：打开I2V，上传自己的图片、匹配画布比例、先小幅运动，再运行和保存。单图熟悉后学习首尾帧。
6. 草稿通过后到1344×768横屏或交换宽高的竖屏，保持32倍数；再测试10/15秒。量化/BF16、VAE和加速逐项单变量对比，不根据模型文件大小断言显存占用。
7. 人物参考：单人、无遮挡、无切镜；目标照片清晰。视频预处理24fps/124帧，短片补尾帧，输出也124帧。提示词Picture1定外观、Video1定动作与镜头；第一轮不接音频参考。
8. 人物替换需评估身份、转头、服装、动作、背景和闪烁；生成MP4不等于质量通过。参考生成会重建背景，不能保证像素级保留。
9. 基础与社区增强图分别归档，增强版按作者DMD8step配方，不与基础20step混用。只在真实生成和质量验收通过后标记可用。
10. 原声按输出实际帧数裁剪/补静音，在最终CreateVideo或FFmpeg合成端使用；不把音频参考当成复制原声，不用`-shortest`掩盖时长错误。严格保留背景时再扩展遮罩合成。

## 五、八卡、API、验收与交付

- 独立GPU0—7实例、端口8188—8195；共享模型，独立input/output/temp/user与数据库；每实例先串行队列。磁盘共享不等于内存共享。
- systemd模板提供start/stop/restart/status/logs/enable/disable，先安装模板，不自动启动/启用全部实例。按1/2/4/8逐级测试主机内存和磁盘吞吐。
- API使用界面导出的API JSON，POST `/prompt`记录`prompt_id`，通过`/ws`或`/history/{prompt_id}`查状态。上传、提交、查询、结果读取始终同一实例。收据记录实例地址，普通界面JSON应拒绝误提交。
- 环境：八卡识别、矩阵、真实H3生成；功能：文生/图生/人物替换；质量：逐帧与原片对照；并发：逐级无OOM/串写/系统内存耗尽；离线：断外网后可运行。`--offline`限制前端并禁partner API，不是系统防火墙。
- 基准每类10个任务，并发每实例至少3个连续任务，记录冷/热、排队、耗时、显存、主机内存、错误与合格产出。复测改变Seed，避免缓存冒充生成速度。
- 归档服务器配置、完整依赖、模型revision/哈希、原始下载链接、UI/API JSON、样例输入、Seed、输出MP4、质量和性能报告、启动/备份/回滚说明。
- 本轮交付本地文字教程、工作流与脚本；按真实服务器界面截图、模型权重及GPU/质量报告按用户要求待后续服务器阶段完成，不用示意图冒充实测截图。
- 商业用途按实际基础模型与附加权重的许可分别核对；上游许可快照位于`licenses/`，不能将BFS LoRA许可套用到其全部资产。
