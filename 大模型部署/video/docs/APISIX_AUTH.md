# 现有 APISIX 路由鉴权与 ComfyUI 后台运行

2026-10-31，根据用户贴出的路由整理。以下为准备好的操作步骤，尚未在服务器执行。

```text
浏览器 → APISIX（.3，HTTPS + Basic Auth）→ 10.157.64.11:8188（systemd）
```

无需再装 Nginx。登录是浏览器原生用户名/密码弹框，不是独立登录页面；登录后的用户共用同一个 ComfyUI、任务队列和文件。前台启动命令被 systemd 接管后，关闭 SSH 不会停止 ComfyUI。

本次已知配置：

- APISIX 主机：10.157.127.3；用户实际查询管理接口为 `http://127.0.0.1:9080/apisix/admin`，不是默认的9180直连地址。
- ComfyUI 路由ID：`00000000000000000065`，入口 `/comfyui`、`/comfyui/*`，WebSocket已开启。
- 上游：`10.157.64.11:8188`，保留现有两组 proxy-rewrite 规则。
- 其他路由 mass、admin-ui不修改。APISIX版本尚未提供；以下使用官方3.10及当前文档均有的 Consumer basic-auth 配置。

## 1. 在 .11 配置后台服务

先核对数据盘和环境。这里的服务要求 `/data` 是挂载点；若你后来采用其他存储布局，应先调整该条件，不要直接删除检查绕过缺盘问题。

```bash
findmnt --mountpoint /data
test -x /data/video-ai/miniforge3/envs/video-h3/bin/python
test -f /data/video-ai/ComfyUI/main.py
```

有任何一项失败，先恢复环境。停止原前台进程：在原终端按Ctrl+C。如果以前启用过 `video-ai@0.service`，先停止并禁用该实例，避免两个服务争用GPU0和8188；无需停止其他GPU服务。

将更新部署包中的 [服务文件](../config/comfyui-gpu0.service) 复制到 `.11` 后，在部署包根目录执行：

```bash
install -m 0644 config/comfyui-gpu0.service /etc/systemd/system/comfyui-gpu0.service
systemctl daemon-reload
systemctl enable --now comfyui-gpu0.service
systemctl status comfyui-gpu0.service --no-pager
```

以上以root执行，沿用用户目前root启动和现有文件权限，没有重新安装Python或模型。模板绑定内网IP `10.157.64.11`，因为APISIX在另一台服务器；监听127.0.0.1将使现有上游不可达。使用固定环境Python，不依赖当前shell是否激活conda。

若原文件已存在，替换前先备份。配置重装后已运行的服务还需 `systemctl restart comfyui-gpu0.service`，enable --now不会重新加载运行中的进程参数。

维护命令：

```bash
journalctl -u comfyui-gpu0.service -n 100 --no-pager
journalctl -u comfyui-gpu0.service -f
systemctl restart comfyui-gpu0.service
systemctl stop comfyui-gpu0.service
systemctl disable comfyui-gpu0.service
```

`journalctl -f`用Ctrl+C退出只停止看日志。restart/stop会中断当前生成，空闲时再操作。disable仅取消开机启动，stop才停止当前进程。本文件与原 `scripts/services.sh` 的回环监听八实例模板是两套互斥的GPU0启动方式。

## 2. 在 .3 备份原路由

以root在bash执行。不要开启 `set -x`，不要把管理密钥或Consumer创建响应贴到聊天。

```bash
umask 077
mkdir -p /root/comfyui-auth-backup
APISIX_ADMIN_URL=http://127.0.0.1:9080/apisix/admin
COMFY_ROUTE_ID=00000000000000000065
read -r -s -p 'APISIX Admin Key: ' APISIX_ADMIN_KEY
printf '\n'
COMFY_ROUTE_BACKUP="/root/comfyui-auth-backup/route-$(date +%Y%m%d-%H%M%S).json"

curl --noproxy '*' -fSs --connect-timeout 5 --max-time 15 \
  -H "X-API-KEY: ${APISIX_ADMIN_KEY}" \
  "${APISIX_ADMIN_URL}/routes/${COMFY_ROUTE_ID}" \
  -o "$COMFY_ROUTE_BACKUP"

python3 -m json.tool "$COMFY_ROUTE_BACKUP"
```

确认备份中的路由ID、upstream、proxy-rewrite正确，出现HTTP错误立即停止。备份变量保存完整JSON响应路径，保留该文件便于回滚。

## 3. 创建一个专用于 ComfyUI 的账号

Consumer内部名称使用 `h3-comfyui-user`，浏览器登录名使用 `comfyadmin`。先在Dashboard确认该Consumer名称和Basic Auth登录名未被其他业务占用；已有同名账号时先核对，不覆盖其他业务账号。

在 `.3` 的同一个终端生成临时凭据文件：

```bash
COMFY_CONSUMER_JSON="$(mktemp /root/comfyui-consumer.XXXXXX)"
python3 - "$COMFY_CONSUMER_JSON" <<'PY'
import getpass
import json
import sys
password = getpass.getpass('设置 ComfyUI 登录密码（不要包含空白或冒号）: ')
confirmation = getpass.getpass('再次输入: ')
if not password or password != confirmation:
    raise SystemExit('密码为空或两次不一致，请重新执行本步骤')
if ':' in password or any(char.isspace() for char in password):
    raise SystemExit('为兼容旧版插件，密码不要包含空白或冒号')
consumer = {
    'username': 'h3-comfyui-user',
    'plugins': {'basic-auth': {'username': 'comfyadmin', 'password': password}},
}
with open(sys.argv[1], 'w', encoding='utf-8') as stream:
    json.dump(consumer, stream, ensure_ascii=False)
PY
```

密码不回显且不写入shell历史。为兼容旧版插件，密码避免空白和冒号；使用密码管理器生成长随机密码。旧版插件可能在info级日志中记录凭据，应核对实际版本并避免启用详细认证日志。[3.10插件实现](https://github.com/apache/apisix/blob/3.10.0/apisix/plugins/basic-auth.lua) 若上一步报错，删除该临时文件，重新执行本步骤；不要继续提交空文件。

创建Consumer，响应保存到权限受限文件，因为API响应可能包含凭据：

```bash
curl --noproxy '*' -fSs --connect-timeout 5 --max-time 15 \
  -X PUT "${APISIX_ADMIN_URL}/consumers" \
  -H "X-API-KEY: ${APISIX_ADMIN_KEY}" \
  -H 'Content-Type: application/json' \
  --data-binary "@${COMFY_CONSUMER_JSON}" \
  -o /root/comfyui-auth-backup/consumer-create-response.json
```

curl成功后，移除含密码的请求文件和响应文件：

```bash
rm -f "$COMFY_CONSUMER_JSON" /root/comfyui-auth-backup/consumer-create-response.json
unset COMFY_CONSUMER_JSON
```

这是写入APISIX配置的操作，由你手动执行。不要将示例密码或同一密码用于Admin Key。

## 4. 只给现有路由增加鉴权

在 `.3` 执行以下PATCH，保留现有上游、路径重写和路由优先级：

```bash
curl --noproxy '*' -fSs --connect-timeout 5 --max-time 15 \
  -X PATCH "${APISIX_ADMIN_URL}/routes/${COMFY_ROUTE_ID}" \
  -H "X-API-KEY: ${APISIX_ADMIN_KEY}" \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'JSON'
{
  "enable_websocket": true,
  "plugins": {
    "basic-auth": {"hide_credentials": true},
    "consumer-restriction": {
      "type": "consumer_name",
      "whitelist": ["h3-comfyui-user"]
    }
  }
}
JSON
```

同一补丁保存在 [apisix-comfyui-auth.patch.json](../config/apisix-comfyui-auth.patch.json)。这是用于标准PATCH的增量对象，不能当完整路由PUT，否则可能丢失原有配置。

basic-auth检查账号密码，hide_credentials不把Authorization转发给ComfyUI。consumer-restriction使用Consumer内部名称，避免共享APISIX上其他Basic Auth账号自动获得此路由权限。没有配置匿名访问。官方标准PATCH合并对象字段；提交后GET确认proxy-rewrite仍存在，WebSocket仍开启，其他路由未改。[Basic Auth](https://apisix.apache.org/docs/apisix/3.10/plugins/basic-auth/)、[Consumer限制](https://apisix.apache.org/docs/apisix/3.10/plugins/consumer-restriction/)、[Admin API的PATCH语义](https://apisix.apache.org/docs/apisix/admin-api/)

## 5. 验证登录、路径和 WebSocket

先在 `.3` 验证现有HTTP入口的鉴权机制。这两条只用于本机回环检查；正常远程登录使用配置了有效证书的HTTPS入口。

```bash
curl --noproxy '*' --connect-timeout 5 --max-time 15 -i \
  http://127.0.0.1:9080/comfyui/system_stats

curl --noproxy '*' --connect-timeout 5 --max-time 15 -i \
  --user comfyadmin \
  http://127.0.0.1:9080/comfyui/system_stats
```

第一条应返回401及 `WWW-Authenticate: Basic ...`；第二条提示输入密码，正确时应返回200和ComfyUI JSON。错误密码应401，其他非白名单Consumer应403。401+挑战头是浏览器弹出登录框的基础，具体行为仍需浏览器实测。

浏览器打开你现有入口的 `/comfyui/`（带尾斜杠），确认登录框、画布、素材上传、视频读取、生成进度均正常。HTTPS域名/端口未提供，不在本说明中虚构地址；Basic Auth本身不加密传输，公网入口应使用HTTPS。只保护首页不够，`/comfyui/*`的接口和WebSocket握手也必须匹配这条鉴权路由。[WebSocket配置](https://apisix.apache.org/docs/apisix/admin-api/)

已有路径重写只改变送到上游的请求路径，不会重写返回HTML或JS里的所有URL。当前保留此规则，不据此断言子路径部署已通过。若登录后画布仍加载失败，在浏览器Network检查是否有请求跑到 `/assets`、`/api`、`/ws` 等根路径；不要为解决404添加无鉴权的通配旁路。需要时改为独立域名在根路径 `/*` 代理，并同样保护全部路径，避免影响mass/admin-ui路由。浏览器WebSocket握手应101，而非401/404；现有enable_websocket不需要再安装websocket-proxy插件。

日后通过CLI批处理，当前videoai.py并没有新增Basic Auth选项：在`.11`本机使用 `http://10.157.64.11:8188`；跨主机客户端使用HTTPS网关并显式携带认证，不能把网关401当作工作流故障。

## 6. 收紧 8188，防止绕过登录

仅绑定 `10.157.64.11` 仍允许同内网机器直连，不等于鉴权。通过 `.11` 的主机防火墙或网络ACL，限制TCP8188只允许APISIX实际来源地址和本机访问。先确认APISIX容器/NAT后的实际源IP，不能仅凭宿主机地址假定它必然是10.157.127.3。

在 `.3` 发请求时，可在 `.11` 观察：

```bash
tcpdump -nn -i any 'tcp dst port 8188'
```

只取包头，不加-A/-X打印含凭据的内容。Ctrl+C停止。若已确认源IP为10.157.127.3，并且 `.11` 的UFW已经active，可将两条规则插到现有通用放行规则之前：

```bash
ufw status numbered
ufw insert 1 allow in proto tcp from 10.157.127.3 to 10.157.64.11 port 8188
ufw insert 2 deny in proto tcp from any to 10.157.64.11 port 8188
ufw status numbered
```

这段只适用于已启用UFW的主机。UFW未启用时，不为了这两条规则直接远程enable或清空规则，应在现有防火墙/网络ACL中添加等效策略，避免影响SSH和其他业务。规则生效后，用新的连接确认：APISIX仍可到上游，其他内网机器不能直连8188。通过堡垒机转发8188的流量可能同样呈现为获准的APISIX来源IP，因此持有堡垒机SSH权限的管理员仍可能绕过网关；普通用户统一使用受保护入口，严格场景需进一步区分网关与SSH来源。[UFW手册](https://manpages.ubuntu.com/manpages/noble/man8/ufw.8.html)

用户路由还显示admin-ui将 `/apisix/admin/*` 代理到9180。管理接口应仅允许受信任管理来源，Admin Key仍须保密；本次不改此路由，不把ComfyUI登录当作APISIX管理面的保护。

## 7. 回滚

- ComfyUI服务：`systemctl disable --now comfyui-gpu0.service`，确认8188释放后才恢复原前台命令；不要同时运行两者。
- 鉴权：使用备份恢复该路由会重新开放原先匿名入口，先限制外部访问再操作。完整恢复仅适用于备份后未有其他管理员修改路由的情况。
- 防火墙：按添加后的编号核对、删除对应两条规则，避免误删其他业务；不要flush/reset防火墙。

需要恢复路由时，在 `.3` 保持上述变量有效，先生成去除服务器生成字段的请求体：

```bash
python3 - "$COMFY_ROUTE_BACKUP" <<'PY' > /root/comfyui-auth-backup/route-restore.json
import json
import sys
with open(sys.argv[1], encoding='utf-8') as stream:
    value = json.load(stream)['value']
for key in ('id', 'create_time', 'update_time'):
    value.pop(key, None)
json.dump(value, sys.stdout, ensure_ascii=False)
PY

curl --noproxy '*' -fSs --connect-timeout 5 --max-time 15 \
  -X PUT "${APISIX_ADMIN_URL}/routes/${COMFY_ROUTE_ID}" \
  -H "X-API-KEY: ${APISIX_ADMIN_KEY}" \
  -H 'Content-Type: application/json' \
  --data-binary @/root/comfyui-auth-backup/route-restore.json
```

配置完成或回滚后，清除shell中的密钥：

```bash
unset APISIX_ADMIN_KEY
```

## 8. 完整卸载 GPU0 的 systemd 服务

在 **`.11`（10.157.64.11）GPU服务器**以root执行。停止服务会中断当前生成，先等任务结束。若只想暂时停止，执行 `systemctl stop comfyui-gpu0.service` 即可，不需要删除服务文件。

### 8.1 停止并取消开机启动

```bash
systemctl disable --now comfyui-gpu0.service
systemctl is-active comfyui-gpu0.service
```

`is-active`预期显示`inactive`，退出码非0是正常结果。如果仍显示`active`、`activating`或`deactivating`，先检查日志并确认进程退出，再继续删除。

### 8.2 清除失败记录并删除已安装的服务文件

下面删除的文件正是安装时复制到 `/etc/systemd/system/` 的文件：

```bash
systemctl reset-failed comfyui-gpu0.service
rm -f /etc/systemd/system/comfyui-gpu0.service
systemctl daemon-reload
```

`disable`已移除该服务的开机启动链接，`daemon-reload`让systemd重新读取配置。如果你额外用过 `systemctl edit`，删除前先用 `systemctl cat comfyui-gpu0.service` 查看是否有专用的 `.service.d/` 覆盖文件，按显示路径核对并清理自己添加的配置；本部署步骤没有创建覆盖文件。

### 8.3 确认卸载结果

```bash
systemctl status comfyui-gpu0.service --no-pager
ss -ltnp 'sport = :8188'
```

服务状态预期提示 `Unit comfyui-gpu0.service could not be found`，命令返回非0属于正常结果；8188不应再由这个ComfyUI进程监听。如果仍有监听，先核对是否是另一个手动进程或旧的 `video-ai@0.service`，不要直接杀掉未知进程。

这次卸载只移除该后台服务，不删除 `/data/video-ai` 下的Python环境、模型、输入素材、输出视频，也不删除部署包中的 `config/comfyui-gpu0.service` 源文件；以后可按第1节重新安装。历史journald日志仍由系统保留，无需为此清空整机日志。

`.3` 上的APISIX路由、Consumer和防火墙规则也继续保留。后端停用后，通过鉴权的网关请求可能返回502/503；若决定停用入口，可在APISIX单独禁用这条ComfyUI路由，不要删除mass或admin-ui路由。

## 本地检查与待实测

服务配置与JSON已准备，文档Shell/Python片段做语法检查。未连接服务器，未写入APISIX，未启动systemd。服务器仍须验证：systemd配置解析、GPU初始化、401/200/403、HTTPS、子路径静态资源/API/WS、上传/视频读取、8188绕过限制，以及下一次计划重启后的自动恢复。后台启动和登录正常也不能替代H3生成验收。
