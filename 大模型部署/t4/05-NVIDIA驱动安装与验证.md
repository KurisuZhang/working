# NVIDIA 驱动安装与验证

## 1. 目标与当前状态

为每台服务器的八张 Tesla T4 安装可用的 NVIDIA 计算驱动，重启后验证八卡识别、驱动版本及错误日志。先在一台完成验收，再在另一台复用已确认的驱动方案。

| 项目 | 已知状态 |
|---|---|
| 系统 | 报告为 Ubuntu 24.04.5 LTS，x86_64 |
| 内核 | 最近采集为 6.8.0-139-generic，执行前复核 |
| GPU | PCIe 已识别八张 Tesla T4 |
| 当前绑定 | 本次两份输出均显示八张 T4 全部绑定 nouveau |
| NVIDIA 工具 | 此前 nvidia-smi 不存在 |
| Secure Boot | 两份输出均为 disabled，Platform is in Setup Mode |
| 存储 | 两台 /data 均已挂载并通过 nd 写入测试；重启持久化待复验 |
| 已有 PCIe 线索 | 部分设备 CorrErr、UnsupReq、AdvNonFatalErr 及 LaneErrStat 置位，需保留复查 |

部署方式已确定为单机 Docker：宿主机驱动 → Docker 与 NVIDIA Container Toolkit → 容器内 CUDA/PyTorch/NCCL → 推理框架。当前不部署 Kubernetes 或 Device Plugin；宿主机不额外安装完整 CUDA Toolkit。

本项使用 ubuntu-drivers 识别候选，通过 Ubuntu APT 包安装驱动。T4 属于 Turing，支持 NVIDIA open 内核模块；NVIDIA open 与 nouveau 是不同驱动，不能把二者混同。不按旧终端提示直接选择某个版本，也不混用 NVIDIA .run、PPA 和其他仓库安装方式。

本项不安装 CUDA Toolkit、PyTorch、推理框架或 Fabric Manager。八卡 T4 的数量本身不构成安装 NVSwitch 管理组件的理由。

## 本次安装前检查实测

用户分别标注两台的输出，均报告以下值：

| 检查项 | 关键输出 | 解释 |
|---|---|---|
| `uname -r` | 6.8.0-139-generic | 两份输出的运行内核相同 |
| `mokutil --sb-state` | SecureBoot disabled；Platform is in Setup Mode | 当前没有启用 Secure Boot，本次不要求注册 MOK 或更改 BIOS |
| `lspci -Dnnk -d 10de:1eb8` | 八张 Tesla T4；Kernel driver in use: nouveau | 八卡均已枚举，当前使用 nouveau |
| `lsmod` 筛选 | nouveau 3096576 0 | nouveau 已加载；筛选结果没有 nvidia 模块 |
| 包查询 | ubuntu-drivers-common 1:0.9.7.6ubuntu3.7 ii | 驱动识别工具已安装，无需重复安装 |
| 包查询 | nvidia-common、nvidia-prime 为 un | un 表示未安装，不是已安装的 NVIDIA 驱动 |
| 包查询 | libnvidia-*、linux-modules-nvidia-* 未找到匹配包 | 在这些查询范围内未发现已安装库或预编译模块包；不把它扩展为对所有安装方式的完整审计 |
| `df -h / /boot` | 根目录可用 83G；/boot 可用 1.7G | 采集时基础安装空间未见紧张 |

八卡地址均为：`0000:34:00.0`、`0000:35:00.0`、`0000:36:00.0`、`0000:37:00.0`、`0000:9b:00.0`、`0000:9c:00.0`、`0000:9d:00.0`、`0000:9e:00.0`。

### 两台身份与 APT 刷新已确认

| 项目 | 第一台 | 第二台 |
|---|---|---|
| IP | 10.157.64.9、10.157.127.9 | 10.157.64.10、10.157.127.10 |
| 整机序列号 | 28BC12384 | 28C102782 |
| /data | /dev/nvme0n1p1 | /dev/mapper/LocalVolumeGroup-data |
| APT 刷新 | 12.7 MB / 4s，无下载错误 | 12.7 MB / 7s，无下载错误 |

先前两份前置输出中的第二台挂载来源疑点，已由本次身份和挂载输出澄清；不再作为阻塞项。

两台设备识别均将 `nvidia-driver-595-open` 标为 recommended；GPGPU 列表均包含 `595-server-open`、`580-server-open`、`615-server-open` 等，并列出对应 generic 内核模块包。设备推荐的桌面包与本次服务器计算用途所选包区分记录。

`udevadm hwdb is deprecated` 是工具弃用提示；`aplay command not found` 是识别过程的音频工具报错。本次仍返回 T4 识别和候选列表，不因这些提示安装音频组件，也不把它们当作 NVIDIA 模块安装失败。

## 2. 两台精简安装模拟结果

两台模拟结果一致：

```text
nvidia-headless-no-dkms-595-server-open:
  Installed: (none)
  Candidate: 595.91.07-0ubuntu0.24.04.1
0 upgraded, 11 newly installed, 0 to remove and 97 not upgraded.
```

| 组成 | 包与版本 |
|---|---|
| 当前内核预编译模块 | linux-modules-nvidia-595-server-open-6.8.0-139-generic：6.8.0-139.139+1 |
| 无图形、无 DKMS 计算元包 | nvidia-headless-no-dkms-595-server-open：595.91.07-0ubuntu0.24.04.1 |
| 管理工具 | nvidia-utils-595-server：595.91.07-0ubuntu0.24.04.1 |
| 计算库与驱动配套组件 | libnvidia-compute、libnvidia-cfg1、compute-utils、kernel-common、kernel-source 等 595-server 包 |
| 驱动配套固件包 | nvidia-firmware-595-server-595.91.07 |

解释：本次未引入 DKMS、编译工具或 Xorg，也未升级/移除已有包，符合当前预编译计算驱动方案。kernel-source 包被依赖安装不等于采用 DKMS 构建。固件包为驱动配套组件，不是要求手动刷新 GPU VBIOS 或服务器 BIOS。

97 个未升级包表示本次安装不处理这些更新，并非本次依赖解析失败。这里只完成模拟，驱动尚未实际安装。原完整 nvidia-driver 元包方案已移除，不与本方案混用。

## 3. 实际安装

先在第一台 `10.157.64.9 / 28BC12384` 执行。确认 `uname -r` 仍为已模拟的内核；若内核或包清单变化，重新模拟核对。

```bash
uname -r
sudo apt-get install --no-install-recommends \
  "linux-modules-nvidia-595-server-open-$(uname -r)" \
  nvidia-headless-no-dkms-595-server-open \
  nvidia-utils-595-server
```

核对确认提示仍为上述 11 个新增包、无意外升级或移除后输入 Y。安装失败时停止并回传日志，不继续重启。不要在线强制卸载 nouveau，先让驱动包完成配置与 initramfs 处理。

两台 Secure Boot 均关闭，本次不要求 MOK 注册，不更改 BIOS。第一台完成第 4–6 节验收后，第二台 `10.157.64.10 / 28C102782` 使用相同命令和流程；核对实际版本一致。

## 4. 安装后、重启前检查

```bash
sudo dpkg --audit
sudo apt-get check
modinfo nvidia | head -n 25
```

摘取：软件包状态、模块版本、文件路径、许可证和 signer。

解释：本方案没有要求安装 DKMS，不再运行 dkms status。modinfo 显示磁盘上的模块信息，不代表已加载或已获得八卡访问权。若安装了新内核，还要核对下次启动内核对应的模块；安装日志中的构建、签名失败必须先解决。

## 5. 维护重启

确认无运行任务、具备控制台恢复入口，并核对 /data 的 fstab 条目后，在维护窗口执行：

```bash
sudo reboot
```

重新连接后继续下一节。驱动安装后、重启前可能仍运行旧模块或 nouveau，不把此时 nvidia-smi 的失败直接作为最终结论。

## 6. 重启后八卡验证

```bash
uname -r
mokutil --sb-state
findmnt --mountpoint /data
lsmod | grep -E '^(nouveau|nvidia)'
lspci -Dnnk -d 10de:1eb8
cat /proc/driver/nvidia/version
nvidia-smi
nvidia-smi -L
nvidia-smi --query-gpu=index,name,uuid,pci.bus_id,driver_version,memory.total,temperature.gpu --format=csv
nvidia-smi topo -m
sudo journalctl -k -b --no-pager | grep -Ei 'NVRM|Xid|nouveau|verification failed|key was rejected|PCIe Bus Error|AER'
```

通过条件：

- 八张 T4 均由 nvidia 绑定，nvidia-smi 正常返回并显示八个独立 GPU UUID。
- GPU 驱动版本一致，显存容量可正常读取，拓扑命令有结果。
- 无未解决的模块签名、驱动初始化或 GPU Xid 错误；日志关键词需结合完整消息判断。
- /data 重启后仍来自正确的数据分区或逻辑卷。

解释：nvidia-smi 中的 CUDA Version 是驱动支持的 CUDA 版本信息，不等于已经安装 CUDA Toolkit。温度与拓扑输出属于采集值，多卡计算正确性和负载稳定性在下一项继续验证。此前 PCIe 状态位置位仍需复采，不能因为 nvidia-smi 正常就直接关闭该问题。

## 第一台安装后实测结果

根据安装、重启后的回传，第一台（10.157.64.9，序列号 28BC12384）已通过驱动工具与八卡枚举基础验证。以下不是负载稳定性或模型运行验收。

检查命令：

```bash
nvidia-smi
nvidia-smi -L
findmnt --mountpoint /data
```

关键输出摘录：

```text
NVIDIA-SMI 595.91.07
Driver Version: 595.91.07
CUDA Version: 13.2
/data /dev/nvme0n1p1 ext4 rw,relatime
No running processes found
```

| GPU | PCI 地址 | GPU UUID | 温度 | 显存总量 |
|---|---|---|---|---|
| 0 | 34:00.0 | GPU-a6d01ab1-10da-0c95-4927-60c9a24b7044 | 33°C | 15360MiB |
| 1 | 35:00.0 | GPU-6cba66be-a098-2d8b-667f-2a0ddb3695b6 | 34°C | 15360MiB |
| 2 | 36:00.0 | GPU-321e0492-2a3a-bbc6-a9b9-468476961591 | 35°C | 15360MiB |
| 3 | 37:00.0 | GPU-f3f39cef-476f-20f2-c6b1-c9e82ec79d9b | 34°C | 15360MiB |
| 4 | 9b:00.0 | GPU-e50ed6cb-bccf-af61-24d1-5d092355e136 | 34°C | 15360MiB |
| 5 | 9c:00.0 | GPU-7ecba594-ffc9-62e8-41a6-7f4873269871 | 33°C | 15360MiB |
| 6 | 9d:00.0 | GPU-ab1cd6d7-65af-c805-5123-66091483db3d | 35°C | 15360MiB |
| 7 | 9e:00.0 | GPU-c3608cbc-5061-fd24-a0dc-aa8ee4653a1d | 35°C | 15360MiB |

解释：八张 GPU 均具有独立 UUID，显存各 15360MiB（15GiB），合计 120GiB 分布在八卡，并非一块可直接使用的统一显存。采集时显存使用均为 0MiB、GPU 利用率 0%、P8 状态，温度为 33–35°C、功耗 9–13W、功率上限 70W；这些属于空闲快照，不能代替负载测试。

输出中的 Volatile Uncorr. ECC 均为 0，仅说明所显示的易失性不可纠正 ECC 计数为零，不代表所有历史错误和 PCIe 问题均已排除。Persistence-M 为 Off，当前不据此认定失败。

CUDA Version 13.2 是驱动报告的 CUDA 支持版本信息，不代表已安装 CUDA Toolkit，也不意味着后续容器必须选择 CUDA 13.2。镜像还需匹配 T4、PyTorch、推理框架和准确模型。

/data 重启后仍挂载自预期分区，第一台的数据盘重启持久化已得到本次验证。第二台的驱动安装与重启输出尚未提供；第一台的模块详情、拓扑、内核错误日志和实际计算测试仍需后续补齐。

## 7. 异常处理与回传

| 表现 | 先回传的证据 |
|---|---|
| nvidia-smi 不存在 | 安装日志、已安装驱动及 utils 包列表 |
| 无法与驱动通信 | 实际内核、lsmod、modinfo、Secure Boot、内核日志 |
| Driver/library version mismatch | 加载模块版本、包版本及是否已重启；不要直接 purge |
| 少卡或初始化失败 | 八卡 lspci、nvidia-smi -L、NVRM/Xid 日志、PCIe 详情 |
| nouveau 仍绑定 | 完整安装日志、blacklist 配置、实际 initramfs 和启动日志 |

当前状态：**第一台驱动 595.91.07 已运行，八卡识别及 /data 重启挂载基础验证通过；第二台驱动、八卡绑定、拓扑与重启挂载也已验证，详见第 06 项。多卡拓扑、日志、计算与负载稳定性尚未验收。**

## 8. 官方参考

- [Ubuntu Server NVIDIA 驱动安装](https://ubuntu.com/server/docs/nvidia-drivers-installation/)：计算用途安装入口及签名模块方案。
- [NVIDIA 内核模块说明](https://docs.nvidia.com/datacenter/tesla/driver-installation-guide/kernel-modules.html)：Turing 及更新架构支持范围与模块类型。

## 第二台重启验收补充

本次回传显示内核仍为 6.8.0-139-generic，Secure Boot 关闭，NVIDIA Open Kernel Module 595.91.07 已加载，八张 T4 全部由 nvidia 绑定；nvidia-smi 及八卡 UUID 列表正常。/data 仍挂载自 LocalVolumeGroup-data，第二台数据盘重启持久化也已验证。

内核筛选日志仅见此前同类 ACPI 能力提示及 NVIDIA 模块加载记录，未见 Xid 或明确驱动初始化错误。lspci 的 Kernel modules 列出 nouveau 仅表示候选模块，实际绑定以 Kernel driver in use 为准；本次 lsmod 未显示 nouveau。

登录提示无法连接 changelogs.ubuntu.com/meta-release-lts，是发行版升级元数据站点访问问题，不是 GPU 驱动故障；不能据此否定已成功的 APT 刷新或八卡结果。实际计算与持续负载尚未验收。
