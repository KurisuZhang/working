# Ubuntu 部署、运行与维护

本手册是带到服务器后的执行步骤。2026-10-26根据你的日志和反馈记录了服务启动与内网网页访问成功；2026-10-28根据你的实际登录路径补充经堡垒机的SSH隧道。视频生成仍待验收。我未通过SSH连接服务器。

## 你现在从哪里继续

**2026-10-31最新进度：**你已在`.3`的APISIX配置`/comfyui`到`.11:8188`，路由ID为`00000000000000000065`，WebSocket已启用。按[APISIX登录与后台运行](APISIX_AUTH.md)设置鉴权和独立GPU0 systemd服务；该服务监听内网IP，不同于旧回环八实例模板。配置尚未实际应用。

2026-10-29历史检查时，`/data`不存在，fstab没有对应条目，nvme0n1临时只读查看仅见lost+found。正式挂载结果仍未收到；启动前先确认下方[数据盘挂载](#数据盘挂载先于安装和下载)和环境文件。此前服务运行记录不能视为当前环境仍然存在。

约定部署包位置为 `/data/h3-deployment-kit`，运行数据位置为 `/data/video-ai`，GPU服务器内网地址为 `10.157.64.11`。通过公网 `211.143.159.218:8224` 登录堡垒机（你描述的内网地址为 `10.157.127.3`），再执行 `ssh nd@10.157.64.11` 到达GPU服务器。

恢复部署环境后，优先按上述APISIX专门步骤启动后台服务，访问网关的HTTPS入口。下方保留手动启动及SSH转发作为排错参考，这些方式本身没有ComfyUI账号密码鉴权。网页接通后，按[零基础手册的“导入学习图”](BEGINNER_GUIDE.md#2-导入学习图)开始练习。

## 传输部署包

在自己电脑将整个目录复制到服务器用户目录，或传输发布ZIP后解压。例如：

```bash
scp dist/h3-deployment-kit.zip 用户名@服务器地址:~/
ssh 用户名@服务器地址
python3 -m zipfile -e h3-deployment-kit.zip .
cd ~/h3-deployment-kit
```

也可用SFTP传整个文件夹。自定义SSH端口时，ssh使用`-p`、scp使用`-P`。

新部署可选择`~/h3-deployment-kit`；你当前已经使用`/data/h3-deployment-kit`，继续保留即可，不要为匹配示例移动目录。运行数据位置`/data/video-ai`。后续systemd记录部署包的绝对路径，装完服务后不要随意移动它。

## 数据盘挂载：先于安装和下载

安装脚本只创建`/data/video-ai`目录，不负责挑盘、分区、格式化或挂载；现有doctor也不能代替挂载点检查。此前流程未将这项检查充分前置，现补齐。目录叫`/data`本身不代表数据位于NVMe；没有独立挂载时，新建目录会使用所在文件系统的空间。

先在GPU服务器查看：

```bash
ip -br addr
lsblk -o NAME,SIZE,TYPE,FSTYPE,UUID,MOUNTPOINTS
findmnt --mountpoint /data
findmnt --fstab -o SOURCE,TARGET,FSTYPE
```

### 当前这台服务器的已知状态

- IP为10.157.64.11，根逻辑卷100G；用户df显示根文件系统总容量98G、已用29G、可用65G。
- nvme0n1为3.5T，整盘已是ext4，UUID为`6742dff7-9462-4cfa-b5cc-088820a18c3f`，不需要重新分区或格式化。
- 用户临时以`ro,noload`挂在`/mnt/video-data-check`，df显示已用28K，目录仅见lost+found。这个观察没有找到此前模型或部署环境；不能承诺正式挂载会恢复旧安装。
- nvme1n1没有识别出文件系统；本次不操作它，也不将其认定为可以清空的盘。
- `/data`目前不存在，fstab中也没有数据盘条目。以下UUID仅适用于这台已核对的服务器，其他机器必须重新确认。

### 1. 将现有ext4正式挂到/data

下面在GPU服务器以root执行，不需要任何`mkfs`、`wipefs`或分区命令。一段段执行，出现错误先停止并保留原始报错：

```bash
umount /mnt/video-data-check
mkdir -p /data
mount -t ext4 UUID=6742dff7-9462-4cfa-b5cc-088820a18c3f /data
findmnt --mountpoint /data -o SOURCE,TARGET,FSTYPE,OPTIONS
df -hT /data
ls -lah /data
```

先卸载临时只读挂载，再正常挂载，不将`ro,noload`直接当作运行模型的挂载选项。成功时目标是`/data`、来源是当前nvme0n1文件系统，OPTIONS应含`rw`，容量约3.5T。正常挂载可能按ext4机制回放日志，再次以目录实际内容为准。

### 2. 按UUID配置开机挂载

根据用户刚提供的fstab，这个UUID及/data均尚无条目。先备份，再在没有该UUID条目时添加，避免同一命令重复添加：

```bash
cp -a /etc/fstab "/etc/fstab.before-video-data.$(date +%Y%m%d-%H%M%S)"

if ! grep -qE '^[[:space:]]*UUID=6742dff7-9462-4cfa-b5cc-088820a18c3f[[:space:]]' /etc/fstab; then
  printf '%s\n' 'UUID=6742dff7-9462-4cfa-b5cc-088820a18c3f /data ext4 defaults,nofail 0 2' >> /etc/fstab
fi

findmnt --verify --verbose
systemctl daemon-reload
findmnt --fstab --target /data
```

如果在此期间其他管理员已经添加了/data条目，先核对现有配置，不再照抄追加。`findmnt --verify`出现错误时先处理，不直接重启。UUID用于避免设备编号变化影响挂载；systemd系统修改fstab后执行daemon-reload。[fstab说明](https://man7.org/linux/man-pages/man5/fstab.5.html)

`nofail`允许数据盘缺席时系统继续开机，所以安装、下载和启动ComfyUI之前仍须确认`findmnt --mountpoint /data`显示正确数据盘，不能在挂载失败后往根分区继续写。后续配置自动启动服务时，也要给数据盘增加启动依赖或挂载检查；本次没有修改现有systemd模板。

### 3. 确认数据和目录权限

再次查看/data。如果仍只有lost+found，这块盘上尚未发现之前的`video-ai`或`h3-deployment-kit`；先核对原安装是否在其他系统、容器或目录，不把“挂载完成”误记为“旧模型已恢复”。

确定继续使用nd账号部署时，root可只为两个工作目录设置所有者：

```bash
id nd
install -d -o nd -g "$(id -gn nd)" /data/video-ai /data/h3-deployment-kit
```

先确认id命令成功再执行下一条。不要递归修改整块盘的所有权。恢复部署包、环境和模型后再启动ComfyUI；挂载前的安装步骤不能代替文件存在性检查。此次远程挂载与fstab修改尚待用户执行，不是已完成验收。

## 服务器盘点与安装

先完成数据盘挂载，确认`findmnt --mountpoint /data`和`df -hT /data`显示预期的NVMe容量，再执行以下命令。

```bash
python3 videoai.py doctor
bash scripts/install_ubuntu.sh --check-only
bash scripts/install_ubuntu.sh
```

doctor只读取系统信息。安装脚本限定Ubuntu22.04/24.04 x86_64、要求可用NVIDIA驱动R580+，不升级驱动、不重启。失败先看原因；不会自动覆盖已有不同版本或已修改的ComfyUI。

安装会调用sudo安装系统依赖并创建数据根目录，独立安装Miniforge与Python3.12，安装固定ComfyUI和cu130 PyTorch。首次稳定索引解析出的实际依赖保存在`/data/video-ai/reports/install-resolved-requirements.txt`；矩阵测试保存在`gpu-smoke.json`。这不是H3生成报告。

Miniforge安装器固定为`26.9.4-1`，安装包与SHA256校验文件均使用带版本号的官方文件名，保存在`$VIDEO_ROOT/downloads`（默认`/data/video-ai/downloads`），不在部署包目录。校验通过后才会安装。旧脚本若在校验文件下载时报404，替换为本包修复后的`scripts/install_ubuntu.sh`，重新执行`bash scripts/install_ubuntu.sh`即可；无需手动改名或跳过校验。已有本安装路径的Conda会继续复用。

已有其他Conda环境不修改；本包统一管理`/data/video-ai/miniforge3/envs/video-h3`，避免启动脚本与环境位置不一致。

## 模型下载与检查

```bash
source /data/video-ai/miniforge3/etc/profile.d/conda.sh
conda activate /data/video-ai/miniforge3/envs/video-h3
python videoai.py download-models && python videoai.py verify-models
```

下载默认使用 HF 镜像 `https://hf-mirror.com`，启动时会打印实际下载地址。若要指定其他源，在命令前设置 `HF_ENDPOINT`，例如 `HF_ENDPOINT=https://huggingface.co python videoai.py download-models` 可切回官方源。[镜像使用说明](https://hf-mirror.com/)

新版下载命令默认设置 `HF_HUB_DISABLE_XET=1`，禁用 Xet 下载通道，使用普通 HTTP 下载；已有同名环境变量时保留你的设置。仅切换镜像入口时，HF 仍可能连接 `cas-server.xethub.hf.co`，此次日志就在该通道返回 `401 Unauthorized`。服务器无需再次替换脚本也能先这样重试：

```bash
HF_ENDPOINT=https://hf-mirror.com HF_HUB_DISABLE_XET=1 python videoai.py download-models
```

保留已下载的模型和缓存；此次能否完整下载，仍以服务器重试结果为准。[HF 下载实现说明](https://github.com/huggingface/huggingface_hub/blob/main/src/huggingface_hub/file_download.py)

下载清单固定在`config/models.json`。HF CLI在当前Python环境运行，下载到共享`models`。完整性检查只读取Safetensors头和文件长度，不占用GPU，也不证明推理数值正确。模型按HF下载流程校验，生成通过后再保存完整SHA256用于复现。

新版HF CLI的精确文件清单使用位置参数，不能混成`--include 文件1 文件2 ...`。旧部署包出现`Ignoring --include since filenames have been explicitly set`时，可能漏掉第一个FL2VA权重。将本次更新的`videoai.py`替换到服务器部署目录（你当前为`/home/nd/minimax/h3-deployment-kit`），保留已有模型和缓存，重新执行上面的命令；无需重装环境。新版已修正文件参数并默认使用镜像。

`hf-cli skill is not installed`是给AI工具的可选提示，不要求安装才能下载。网络较慢可在命令前设置`HF_HUB_ETAG_TIMEOUT=20 HF_HUB_DOWNLOAD_TIMEOUT=60 HF_HUB_DISABLE_UPDATE_CHECK=1`。这不保证服务器可访问Hugging Face；连接问题应先用短超时元数据请求核实，不凭无进度条判断传输故障。

自行下载时保持子目录：`diffusion_models/`、`text_encoders/`、`vae/`、`loras/`。不要将原始Diffusers目录误放成Comfy单文件加载器权重。

## 单卡启动和停止

以下为前台排错方式。正式后台运行＋登录保护按[APISIX步骤](APISIX_AUTH.md)操作；不要同时启动这条命令和GPU0 systemd实例。

### 1. 单机启动：监听 0.0.0.0

在 `.11`（`10.157.64.11`）服务器执行。若已有服务占用 8188，先在原启动终端按 `Ctrl+C` 停止，再运行：

```bash
mkdir -p /data/video-ai/instances/gpu0/{input,output,temp,user}
cd /data/video-ai/ComfyUI

CUDA_VISIBLE_DEVICES=0 \
/data/video-ai/miniforge3/envs/video-h3/bin/python main.py \
  --listen 0.0.0.0 \
  --port 8188 \
  --models-directory /data/video-ai/models \
  --input-directory /data/video-ai/instances/gpu0/input \
  --output-directory /data/video-ai/instances/gpu0/output \
  --temp-directory /data/video-ai/instances/gpu0 \
  --user-directory /data/video-ai/instances/gpu0/user
```

看到 `Starting server` 后，保持终端打开。`0.0.0.0` 表示监听服务器所有 IPv4 网卡；任何能连通 `.11` 的 8188 端口的电脑或服务器，都可以访问 **http://10.157.64.11:8188**。访问时填写实际 IP，不填写 `0.0.0.0`。

这里使用上面的完整命令；`python videoai.py run --gpu 0` 仍固定监听 `127.0.0.1`，不适用于下面的转发方式。

### 2. 通过 .3 服务器 SSH 转发访问 .11

先保持第 1 步的服务运行。`.3` 是 `10.157.127.3`，公网 SSH 入口为 `211.143.159.218:8224`，它需要能访问 `.11:8188`。

在**自己电脑新开一个终端**执行：

```bash
ssh -N -T -i ~/.ssh/bastion_ed25519 \
  -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:18188:10.157.64.11:8188 \
  -p 8224 nd@211.143.159.218
```

连接成功后没有新提示符是正常的，保持这个终端打开，在自己电脑浏览器访问 **http://127.0.0.1:18188**。

访问路径：**自己电脑 18188 → .3 的 SSH 转发 → .11 的 8188 → ComfyUI**。只需这一条 SSH 命令，不需要在 `.3` 上再建立第二段隧道。

### 停止

- **停止 ComfyUI：**在 `.11` 上运行服务的终端按 `Ctrl+C`。
- **断开 SSH 隧道：**在自己电脑运行 SSH 的终端按 `Ctrl+C`；这不会停止 `.11` 上的 ComfyUI。

## 八实例systemd管理

当前APISIX入口的GPU0请用[comfyui-gpu0.service](APISIX_AUTH.md#1-在-11-配置后台服务)。下面保留旧的回环监听模板；它与新服务不能同时占用GPU0/8188。

先停止手动启动实例，避免端口占用。保持当前部署包所在目录不变，查看再安装模板：

```bash
bash scripts/services.sh render
bash scripts/services.sh install
bash scripts/services.sh start 0
bash scripts/services.sh status 0
bash scripts/services.sh logs 0
```

安装只写服务模板，不启动全部实例，也不自动启用开机运行。模板以执行安装命令的当前用户运行，用独立Python路径并启用`--offline`。当前模板调用原有run命令，仍监听 `127.0.0.1`，不会继承上方手动启动命令的 `0.0.0.0` 设置；因此不能直接使用上方经 `.3` 连接 `.11:8188` 的转发命令。需要按上方方式访问时，先停止对应systemd实例，再使用手动启动命令。

逐级启动GPU1、GPU2—3、GPU4—7；每一级检查GPU显存、主机内存、Swap、磁盘和实际任务完成情况，再进入下一级。

```bash
bash scripts/services.sh start 1
bash scripts/services.sh restart 0
bash scripts/services.sh stop 0
bash scripts/services.sh enable 0
bash scripts/services.sh disable 0
```

enable/disable只改变开机启动设置，当前运行状态分别用start/stop控制。不得在质量和容量验收前一次性enable八个实例。

## 视频预处理与原声合成

Ubuntu安装脚本提供FFmpeg/FFprobe。在服务器上执行：

```bash
bash scripts/prepare_video.sh source.mp4 guide_124.mp4 original_124.wav
```

输出24fps/124帧视频，无声；短输入补尾帧，长输入取前124帧。WAV按124/24秒裁剪或补静音；源片无音轨则生成等长静音。已有目标文件会拒绝覆盖。

把`guide_124.mp4`上传到ComfyUI Load Video；也可先把源片上传到实例input，在服务器对这个文件执行预处理，再在Load Video选择生成的文件。相对路径按当前终端目录解析。人物参考图的输出长度保持124帧、24fps。

需要原声的最终合成：

```bash
bash scripts/mux_audio.sh generated.mp4 original_124.wav final_original_audio.mp4
```

按生成视频实际长度匹配音轨，画面不重新编码，音轨编码为AAC。没有使用`-shortest`来掩盖错位。多镜头和不同起始时间的原声须记录每段实际时间范围后再拼接。

## API批处理的最小路径

先在界面生成成功并导出API格式JSON；普通UI JSON不能直接提交。素材必须已上传或放进选定实例input，API中的文件名使用该实例能看到的名称。

```bash
python videoai.py submit exported_api.json \
  --server http://10.157.64.11:8188 --receipt job_001.json
python videoai.py history job_001.json
```

以上地址用于直接访问 `.11`；在 `.11` 本机提交也可用 `http://127.0.0.1:8188`，在自己电脑通过 SSH 隧道提交时改为 `http://127.0.0.1:18188`。运行这些工具前切换到部署包目录，并使用已激活的 video-h3 环境。

收据记录server与prompt_id，history据此查询同一实例。收据必须使用尚不存在的新文件名，不能覆盖API工作流。工具在发送任务之前独占创建收据，防止重名和不可写目录造成已排队却丢失记录。网络异常会保留`submission_error_or_unknown`状态；请先查看该实例队列，勿直接重复提交。

历史为空可能尚未完成；查看队列或稍后再查。工具不会把任务随机分发到其他实例。批量时每次另存任务收据、改变Seed并记录输入，避免缓存影响性能统计。

ComfyUI另提供`/ws`实时进度接口；本包提供基础提交和收据查询，不额外建立新的API服务、账户和计费系统。

## 离线、环境归档与恢复

下载完全部所需权重后，在[单卡启动命令](#单卡启动和停止)末尾加上 `--offline`，并实际断外网运行三类任务。保留电脑与服务器之间的内网连接。此参数限制前端与partner节点，不是系统防火墙，第三方节点仍需离线验收。

成功生成后记录环境：

```bash
bash scripts/freeze_environment.sh
bash scripts/freeze_environment.sh --hash-models
```

后者会读取全部基础模型计算SHA256，耗时取决于磁盘。归档目录位于`/data/video-ai/reports/时间戳/`。同时保存验证通过的UI/API图、扩展commit、素材和输出；安装报告不能代替验收报告。

备份模型清单、实例user、已验证工作流、输入素材和正式output。临时目录不是正式输出。不要在有未保存工作流或运行任务时直接清理实例目录。

更新前停止受影响实例、备份数据库及工作流，保留当前环境；在新目录/实验实例验证新版本，不直接升级整套八实例。恢复时还原旧环境/代码/工作流并重启对应服务。恢复权重时验证哈希，恢复服务时检查包路径和运行用户。
