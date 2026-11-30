# Ubuntu 系统基础配置与更新

## 1. 当前结论

以下依据主机 `nd` 本次输出整理，不扩展为另一台服务器的实测结果。

- 运行内核为 `6.8.0-139-generic`。
- 根文件系统可用 83G，当前使用率 12%；启动分区与根目录 inode 未见空间紧张。
- dpkg 审计无输出，APT 依赖检查未报错，未列出失败的 systemd 单元。
- 检查时未发现 `reboot-required` 标记。
- 已读取 noble 系列 Ubuntu 软件源配置；本次基础检查未提供软件源刷新结果，后续两台已成功刷新，见第 05 项。
- ca-certificates 与 curl 已安装，curl 可正常运行；本次安装命令未升级或新增软件包。

## 2. 内核与文件系统空间

检查命令：

```bash
uname -r
df -h / /boot /boot/efi
df -i /
```

关键输出摘录：

```text
6.8.0-139-generic
Filesystem                         Size  Used Avail Use% Mounted on
/dev/mapper/ubuntu--vg-ubuntu--lv   98G   11G   83G  12% /
/dev/sda2                          2.0G  105M  1.7G   6% /boot
/dev/sda1                          1.1G  6.2M  1.1G   1% /boot/efi
Filesystem                         Inodes IUsed   IFree IUse% Mounted on
/dev/mapper/ubuntu--vg-ubuntu--lv 6553600 98900 6454700    2% /
```

解释：此前 lsblk 显示根逻辑卷为 100G，本次 df 显示文件系统总量约 98G，两者统计对象和显示口径不同。当前根目录可用 83G、inode 使用率 2%，可作为基础工具准备的空间依据；不能据此确认完整模型、缓存和运行环境均能放下。模型目录与两块 NVMe 的使用仍在第 04 项规划。

## 3. 软件包、失败服务与重启标记

检查命令：

```bash
sudo dpkg --audit
sudo apt-get check
systemctl --failed --no-pager
if [ -f /var/run/reboot-required ]; then
    cat /var/run/reboot-required
    if [ -f /var/run/reboot-required.pkgs ]; then
        cat /var/run/reboot-required.pkgs
    fi
else
    echo '未发现 reboot-required 标记'
fi
```

关键输出摘录：

```text
# dpkg --audit 无输出
Reading package lists... Done
Building dependency tree... Done
Reading state information... Done

0 loaded units listed.
未发现 reboot-required 标记
```

解释：本次未发现 dpkg 审计问题或 APT 依赖错误，systemd 未列出失败单元。未发现重启标记只是采集时的状态，不代表后续安装驱动不需要重启。安装命令执行后再次运行 dpkg 审计及 APT 检查，仍未报告问题。

## 4. Ubuntu 软件源配置

检查命令：

```bash
sudo ls -l /etc/apt/sources.list.d
sudo cat /etc/apt/sources.list.d/ubuntu.sources
```

目录输出摘录：

```text
ubuntu.sources
ubuntu.sources.curtin.orig
```

实际 `ubuntu.sources` 内容：

```text
Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates noble-backports
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu/
Suites: noble-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
```

解释：已查看的配置使用 Ubuntu 24.04 对应的 noble 系列，包含更新、backports 和安全源，指定了 Ubuntu 归档签名密钥。`.curtin.orig` 是保留文件，不是以 `.list` 或 `.sources` 结尾的有效源文件。本次未修改源，也没有索引刷新或实际包文件下载结果，因此不能标记软件源联网验收通过。

## 5. CA 证书与 curl

已执行模拟安装及实际安装命令：

```bash
sudo apt-get -s install ca-certificates curl
sudo apt-get install ca-certificates curl
```

关键输出摘录：

```text
ca-certificates is already the newest version (20260601~24.04.1).
curl is already the newest version (8.5.0-2ubuntu10.13).
0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.
```

验证命令：

```bash
curl --version
dpkg-query -W ca-certificates curl
sudo dpkg --audit
sudo apt-get check
```

关键输出摘录：

```text
curl 8.5.0 (x86_64-pc-linux-gnu) libcurl/8.5.0 OpenSSL/3.0.13
Release-Date: 2023-12-06, security patched: 8.5.0-2ubuntu10.13
ca-certificates  20260601~24.04.1
curl             8.5.0-2ubuntu10.13
```

解释：这两个包原本已安装，本次未新增、升级或移除软件包；命令还报告已将其标记为手动安装。curl 能正常启动，输出包含 HTTP/HTTPS 支持。终端中的“newest”是依据本地包索引判断，不能替代本次未执行的源刷新，也不能仅凭版本输出确认所有 HTTPS 目标均可访问。

## 6. 完成状态与剩余准备

| 项目 | 本次状态 |
|---|---|
| 运行内核 | 已记录 |
| 根目录、启动分区容量与根目录 inode | 已检查 |
| dpkg 审计、APT 依赖 | 两次检查未报告问题 |
| systemd 失败单元 | 未列出失败单元 |
| 重启标记 | 初次检查时未发现 |
| Ubuntu 源配置 | 已记录，未修改 |
| ca-certificates、curl | 已安装并验证版本 |
| APT 索引刷新与更新候选列表 | 后续两台索引刷新成功（见第 05 项）；完整更新候选列表未提供 |
| 自动更新与自动重启策略 | 未提供结果 |
| DKMS、编译工具和匹配内核头文件 | 未提供结果，按第 05 项驱动方案准备 |

基础检查与工具确认已完成；未执行系统升级、内核更换或驱动安装。软件源刷新、自动更新策略和驱动前置环境不标记为已完成。

如继续补齐软件源及更新策略记录，可执行以下命令；这里仍为待执行步骤：

```bash
sudo apt-get -o APT::Update::Error-Mode=any update
apt-cache policy ca-certificates curl build-essential dkms "linux-headers-$(uname -r)"
apt list --upgradable
systemctl list-timers --all --no-pager 'apt-*'
apt-config dump | grep -Ei 'APT::Periodic|Unattended-Upgrade::Automatic-Reboot'
```

索引刷新会更新本地缓存，不升级已安装软件。编译工具、DKMS 和头文件是否安装，在驱动方案确定后处理，不在此直接执行安装或全系统升级。
