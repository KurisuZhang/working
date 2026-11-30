# T4 单机 RAG 检索服务

目标机为 `10.157.64.10`。Compose 管理五个容器，模型、数据库、配置、部署环境和缓存位于 `/data/rag`。Docker 镜像层与容器日志沿用已有的 Docker 存储。

| 服务 | 内网地址 | 资源 |
| --- | --- | --- |
| BAAI/bge-m3 | `POST http://10.157.64.10:8081/embed` | GPU 6，FP16、CLS 池化、1024 维 |
| BAAI/bge-reranker-large | `POST http://10.157.64.10:8082/rerank` | GPU 7，FP16 |
| Milvus 2.6.26 | `http://10.157.64.10:19530` | CPU，COSINE 示例集合 |
| etcd、MinIO | Compose 网络内的 `etcd:2379`、`minio:9000` | 各自的持久化目录 |

三个业务端口在内网免鉴权访问，Milvus 健康检查使用宿主机回环地址 `127.0.0.1:9091`。当前配置支持每段向量化输入最多 1024 tokens；重排时问题与单条候选合计最多 512 tokens（含特殊标记）。超过长度会自动截断。

## 首次部署

将 `compose.yaml`、`deploy.sh`、`test_rag.py` 放到服务器的 `/data/rag`，在该机用 root 执行。已有内嵌 etcd 的 Milvus 及业务数据时，需要先安排数据迁移；本配置按独立的 `storage/` 空目录启动新实例。

```bash
cd /data/rag
bash deploy.sh prepare
bash deploy.sh start
```

1. `prepare` 安装缺失的 Compose 插件，使用清华 PyPI 源建立 venv、从 ModelScope 下载模型、从 DaoCloud 补齐缺少的镜像，并启动和验证 Milvus、etcd、MinIO。它在第一次部署时生成 `.env`，后续复用其中的 MinIO 密码。
2. 开始 `start` 前暂停向 ComfyUI 8194、8195 直接提交新任务。脚本核对卡号与 UUID、检查队列，在本机 Wan WebUI 的八个队列空闲时通过 systemd 将其分发范围设为 GPU 0–5。它随后停用并屏蔽 `wan-comfyui@6.service` 和 `wan-comfyui@7.service`，启动 TEI，检查每个容器可见的 GPU，并运行中文入库、召回和重排测试。
3. 首次交付时执行下面的持久化验收。它短暂停止并重建三个数据库容器，再用同一组数据做只读检索。

```bash
cd /data/rag
bash deploy.sh persistence
```

## 在业务机上测试

向量接口接收文本数组，每段返回一个向量。重排结果中的 `index` 是候选文本在原数组中的位置，从 0 开始。

```bash
curl -fsS http://10.157.64.10:8081/embed -H 'Content-Type: application/json' \
  -d '{"inputs":["如何重置 VPN 密码？"],"normalize":true}' |
  python3 -c 'import json,sys; print(len(json.load(sys.stdin)[0]))'

curl -fsS http://10.157.64.10:8082/rerank -H 'Content-Type: application/json' \
  -d '{"query":"如何重置 VPN 密码？","texts":["在前台登记访客。","通过自助服务平台重置 VPN 密码。"]}'

curl -fsS http://10.157.64.10:19530/v2/vectordb/collections/list \
  -H 'Content-Type: application/json' -d '{}'
```

完整内网验收需将 `test_rag.py` 复制到业务机，使用装有 `requests` 和 `pymilvus>=2.6,<2.7` 的 Python 环境。服务器端首次 `start` 会创建测试集合。

```bash
RAG_HOST=10.157.64.10 python3 test_rag.py --read-only
```

验收应看到 3 条召回结果，自助平台重置密码的段落排第一，最后打印 `PASS`。测试集合为 `rag_smoke_bge_m3`。

## 维护和恢复

```bash
cd /data/rag
docker compose ps
docker compose logs --tail=80 embedding reranker milvus etcd minio
venv/bin/python test_rag.py --read-only
```

数据库状态分布在 `storage/etcd`、`storage/minio`、`storage/milvus`。保留这三个目录和 `.env`。日常启动整套服务用 `docker compose up -d --wait`。

**仅在要把 GPU 6、7 还给 ComfyUI 时**执行以下命令。它会停止两个模型服务，恢复两个 ComfyUI 实例，并在重启 Wan WebUI 后恢复八卡分发。选择无出图任务的时段。

```bash
cd /data/rag
docker compose stop embedding reranker &&
systemctl unmask wan-comfyui@6.service wan-comfyui@7.service &&
systemctl enable --now wan-comfyui@6.service wan-comfyui@7.service &&
rm -f /etc/systemd/system/wan-webui.service.d/90-rag-gpus.conf &&
systemctl daemon-reload &&
systemctl restart wan-webui.service
```
