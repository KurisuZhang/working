# H3 八卡部署包与零基础操作指南

为 **8×RTX PRO 6000D 84GB、Ubuntu 22.04/24.04 x86_64、全部本地推理**准备。

**2026-10-31最新入口：**你已在`.3`的APISIX配置`/comfyui`路由到`.11:8188`。现在按[APISIX登录与后台运行](docs/APISIX_AUTH.md)操作：systemd后台服务＋现有路由Basic Auth，无需额外Nginx。配置已准备，尚未在服务器执行或验证。

**磁盘历史待核对：**2026-10-29检查时`.11`的`/data`不存在，nvme0n1临时只读查看仅见lost+found，正式挂载结果尚未贴回。安装或启动前仍需确认[数据盘挂载](docs/OPERATIONS.md#数据盘挂载先于安装和下载)及环境文件，不能把网关路由存在当成后端已正常运行。

部署包在本地整理，未由我连接服务器。根据你在2026-10-26提供的日志和反馈，服务器已启动ComfyUI，网页 **http://10.157.64.11:8188** 已可访问；真实视频生成、质量和八卡并发仍待验收。

2026-10-28的SSH隧道诊断属于历史记录；现在采用APISIX入口时，使用它实际配置的HTTPS域名/端口及`/comfyui/`路径。

## 曾毓群灰西装人物替换项目

新增 [Project1 操作说明](project1/README.md)：专用原生节点工作流、已准备的124帧短片、两份补充LoRA下载与校验方法。已做本地验证，尚未完成实际GPU生成。

## 先读哪里

1. **现在先看[APISIX登录与后台运行](docs/APISIX_AUTH.md)**，按顺序完成服务、账号、路由和访问限制；通过后再看[零基础操作手册](docs/BEGINNER_GUIDE.md#2-导入学习图)，练习视频生成。
2. [服务器部署和运维](docs/OPERATIONS.md)：下次启动、内网直连与SSH隧道、缺包和端口排错、八实例服务、备份、视频预处理；已经完成的安装不用重做。
3. [完整计划](docs/PLAN.md)：保留原来的部署、学习、八卡扩展流程和下载资源，需要了解整体安排时再查。
4. [验收清单](docs/ACCEPTANCE.md)：区分静态检查、真正生成与效果合格。

## 可以直接导入学习的文件

JSON 下载到自己的电脑后，在 ComfyUI 网页按 **Ctrl+O（Mac：Cmd+O）**打开。模型仍放在服务器。

| 顺序 | 学习文件 | 说明 |
|---|---|---|
| 1 文生视频 | [01_h3_t2v.json](workflows/learning/01_h3_t2v.json) | 固定官方模板副本；中文标注、简单提示词、5秒、Turbo关闭 |
| 2 图生视频 | [02_h3_i2v.json](workflows/learning/02_h3_i2v.json) | 上传自己的图片，先匹配宽高比 |
| 3 人物参考/替换基础 | [03_h3_character_reference.json](workflows/learning/03_h3_character_reference.json) | 已补核心 Load Video → Get Video Components → Ref2VA 连线；照片和24fps/124帧视频均需自己上传 |
| 补充 多图参考 | [04_h3_multi_image_reference.json](workflows/learning/04_h3_multi_image_reference.json) | 三张图片入口已接好；Prompt用 `<Picture 1>` 等引用，详见[多图操作说明](docs/MULTI_IMAGE_GUIDE.md) |
| 4 人物替换增强 | [04_bfs_character_swap_v1.1.json](workflows/upstream/04_bfs_character_swap_v1.1.json) | 作者完整原图，额外扩展较多；依赖见下方说明，未做服务器验收 |

前三份为本部署包整理的学习图，已检查 JSON 结构和连线，**尚未在实际 ComfyUI 界面和 GPU 上运行验收**。基础参考生成不能保证人物身份或背景完全不变。

2026-10-27新增的多图参考版也仅完成静态检查。`02_h3_i2v.json`用于首帧/尾帧；上传多张图并在Prompt分别引用时，使用上述多图参考版或官方R2V图，不需要源视频。

[原版官方 T2V](workflows/upstream/01_h3_t2v.json)、[原版官方 I2V](workflows/upstream/02_h3_i2v.json)、[原版官方 R2V](workflows/upstream/03_h3_r2v.json) 保留不变，可对照学习。[来源、固定版本和许可](docs/SOURCES.md)。

## 当前完成程度

- 已获取四份真实上游 JSON，固定版本和 SHA256；三份官方图与 ComfyUI v0.42.1 配套模板版本一致。
- 已生成三份学习图并提供连线、模型结构检查和相关单元测试。
- 已提供 Ubuntu 安装、模型下载、单卡启动、systemd 八实例、视频规范化、原声合成与环境归档工具。
- 用户日志显示八卡被识别、GPU0可初始化、ComfyUI v0.42.1已启动；用户反馈内网网页可访问。已补充固定Python路径的启动方式。
- 基础权重加载、真实生成、人物替换质量、八卡容量和离线生成仍须验收。不要把网页可访问或 `reports/static-validation.json` 当作 GPU 生成验收报告。
- 当前环境无 FFmpeg/FFprobe；媒体脚本已做语法检查，执行验收留到装有这两个工具的环境。

## 在当前电脑检查部署包

无需安装第三方 Python 库：

```bash
python3 -m unittest discover -s tests -v
python3 videoai.py validate
python3 videoai.py run --gpu 0 --dry-run
```

重新下载原件（需要联网，不下载权重）：`python3 videoai.py fetch-workflows`。已被修改的原件会拒绝覆盖。重新生成学习图：`python3 videoai.py build-learning`，此命令会覆盖 `workflows/learning/` 中三份学习文件，个人修改请另存为其他名字。

## 带到服务器之后

以下仅用于从头安装。已安装时不用重装；新的后台启动及APISIX登录配置见[专门步骤](docs/APISIX_AUTH.md)。不要同时运行前台命令和systemd服务。

新部署时将整个部署包复制到服务器，例如 `~/h3-deployment-kit/`，阅读 [运维手册](docs/OPERATIONS.md) 后执行：

```bash
cd ~/h3-deployment-kit
bash scripts/install_ubuntu.sh --check-only
bash scripts/install_ubuntu.sh
source /data/video-ai/miniforge3/etc/profile.d/conda.sh
conda activate /data/video-ai/miniforge3/envs/video-h3
python videoai.py download-models
python videoai.py run --gpu 0
```

上述run命令仅监听服务器`127.0.0.1`，还需按运维手册方式 B 建立SSH隧道才能从电脑访问。安装脚本仅用于 Ubuntu x86_64，不安装驱动、不重启、不自动下载模型或启动八卡。模型下载会占用数十 GB；有意保留为独立步骤。

## 社区增强图的依赖修正

实际原图包含 KJNodes、VideoHelperSuite、H3 Latent Upscaler、RMBG，以及被 bypass 的注意力节点。**不是只需要三个插件，也不是零扩展图**。其中 MiniMaxLowVRAMAttention 的旧 Fearnworks 元数据与当前实现不一致，不要据此盲目安装归档扩展；详见[来源映射](docs/SOURCES.md)。完整库存见 [节点报告](reports/community-node-inventory.json)，配方见 [作者说明快照](docs/upstream/BFS-character-swap.md)。

社区原图保留作者路径、可选分支和模型选择，需要重新选择本机权重；不要将其中出现的所有模型字符串都当成必需下载项。原图与 LoRA 的许可范围不同，不能把整个部署包理解为统一使用某一个上游许可证。[许可文件](licenses/README.md)
