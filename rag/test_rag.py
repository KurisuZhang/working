"""中文文档向量化、Milvus 检索和候选重排验收。"""

import argparse
import math
import os

import requests
from pymilvus import MilvusClient


COLLECTION = "rag_smoke_bge_m3"
DOCUMENTS = [
    "忘记 VPN 密码时，可以在公司自助服务平台点击「重置 VPN 密码」。",
    "差旅报销需要上传发票，并由直属经理审批。",
    "会议室可以在企业日历中预约。",
    "访客进入办公楼前需要在前台登记。",
]
QUESTION = "忘记公司的 VPN 密码怎么办？"


def post(host, port, path, payload):
    response = requests.post(f"http://{host}:{port}/{path}", json=payload, timeout=60)
    response.raise_for_status()
    return response.json()


def embed(host, texts):
    vectors = post(host, 8081, "embed", {"inputs": texts, "normalize": True})
    if len(vectors) != len(texts):
        raise ValueError("向量数量与输入文本数量不同")
    for vector in vectors:
        if len(vector) != 1024 or not all(map(math.isfinite, vector)):
            raise ValueError("向量维度或数值异常")
    return vectors


def run(db, host, read_only):
    if not read_only:
        vectors = embed(host, DOCUMENTS)
        if not db.has_collection(COLLECTION):
            db.create_collection(
                collection_name=COLLECTION, dimension=1024, metric_type="COSINE",
                auto_id=False, enable_dynamic_field=True,
            )
        rows = [
            {"id": i, "text": text, "vector": vector}
            for i, (text, vector) in enumerate(zip(DOCUMENTS, vectors), start=1)
        ]
        db.upsert(collection_name=COLLECTION, data=rows)
        db.flush(collection_name=COLLECTION)
        print("已写入 4 段中文，各 1024 维")

    db.load_collection(collection_name=COLLECTION)
    hits = db.search(
        collection_name=COLLECTION, data=embed(host, [QUESTION]), limit=3,
        output_fields=["text"], consistency_level="Strong",
    )[0]
    if len(hits) != 3:
        raise ValueError(f"预期召回 3 段，实际 {len(hits)} 段")
    texts = [hit["entity"]["text"] for hit in hits]
    print("Milvus 召回 ID", [hit["id"] for hit in hits])

    ranking = post(host, 8082, "rerank", {"query": QUESTION, "texts": texts})
    if sorted(row["index"] for row in ranking) != list(range(len(texts))):
        raise ValueError("重排索引与候选文本不匹配")
    scores = [row["score"] for row in ranking]
    if not all(map(math.isfinite, scores)) or scores != sorted(scores, reverse=True):
        raise ValueError("重排分数异常")
    for row in ranking:
        print(f'{row["score"]:.4f}  {texts[row["index"]]}')
    if texts[ranking[0]["index"]] != DOCUMENTS[0]:
        raise ValueError("重排第一名未回答 VPN 密码问题")
    print("PASS：Embedding、Milvus 召回、Reranker 均通过")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only", action="store_true", help="使用已入库的数据验收")
    args = parser.parse_args()
    host = os.environ.get("RAG_HOST", "127.0.0.1")
    client = MilvusClient(uri=f"http://{host}:19530", timeout=30)
    try:
        run(client, host, args.read_only)
    finally:
        client.close()
