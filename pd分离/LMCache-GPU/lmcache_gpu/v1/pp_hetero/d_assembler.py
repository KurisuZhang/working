import torch
from lmcache.v1.memory_management import TensorMemoryObj, MemoryObjMetadata


def _pd_compact_stage_views(stage_objs):
    """拼接 stage objs → (views, stage_counts) 或 None（非拼接）。

    views = 按 stage 升序的 [T, content_s] uint8 视图（零拷贝，源为
    mooncake 接收缓冲或 fs 截断 buffer）。识别依据（按序）：
    1. get 边界 记录的 _pd_compact_bytes（mooncake 路径）；
    2. raw 字节数整除 传输行宽（pp_aware 已截断改形的 obj）。
    """
    from lmcache_gpu.v1.patch_pd_backend import (
        _PD_LAYER_WIDTHS,
        _pd_row_bytes,
        _pd_get_raw,
    )
    from lmcache_gpu.v1.pp_hetero.compact_d2d import split_widths
    from lmcache_gpu.v1.pp_hetero.manifest import get_manifest

    row = _pd_row_bytes()
    if not (_PD_LAYER_WIDTHS and row):
        return None
    manifest = get_manifest()
    if manifest is None or manifest.pp_stage_count <= 1:
        return None
    stage_counts = [
        manifest.layers_of(s) for s in range(manifest.pp_stage_count)
    ]
    model_w, idx_w, _, _ = split_widths(_PD_LAYER_WIDTHS)
    views, n_tokens = [], None
    for stage, obj in stage_objs:
        t = _pd_get_raw(obj)
        if t is None:
            return None
        br = int(getattr(obj, "_pd_compact_bytes", 0) or 0)
        if br <= 0:
            # fallback：pp_aware 已按 [1,1,nt,row] 截断改形的 obj
            _shape = getattr(getattr(obj, "meta", None), "shape", None)
            if (_shape is not None and len(_shape) == 4 and _shape[0] == 1
                    and _shape[1] == 1 and _shape[3] == row
                    and t.numel() % row == 0):
                br = t.numel()
        if br <= 0 or br % row != 0 or t.numel() < br:
            return None
        nt = br // row
        if n_tokens is None:
            n_tokens = nt
        elif nt != n_tokens:
            return None
        content = stage_counts[stage] * (model_w + idx_w)
        if content > row:
            return None
        views.append(t.reshape(-1)[:br].reshape(nt, row)[:, :content])
    if n_tokens is None:
        return None
    return views, stage_counts


def _pd_assemble_compact(views, stage_counts, src_meta):
    """拼接两段式组装：一次 cat 得 [1, 1, T, Σcontent]；层位置映射记录在返回 obj 上，供 dsa_aware_to_gpu 的
    H2D + 写入使用。"""
    from lmcache_gpu.v1.patch_pd_backend import _PD_LAYER_WIDTHS
    from lmcache_gpu.v1.pp_hetero.compact_d2d import build_slots, assemble_compact

    slots, total = build_slots(_PD_LAYER_WIDTHS, stage_counts)
    full = assemble_compact(views)
    assert full.size(1) == total
    meta = MemoryObjMetadata(
        shape=torch.Size([1, 1, full.size(0), total]),
        dtype=torch.uint8,
        address=0,
        phy_size=full.numel(),
        ref_count=1,
        fmt=src_meta.fmt,
    )
    # 层位置映射同时记录在 meta 与 obj 上：leader 留在 GPU 上的拼接后 KV 数据
    # 替换（_broadcast_or_receive_memory_objs 的 TensorMemoryObj 拷贝）中原
    # 样引用，obj 直传路径则读 obj 属性。
    meta._pd_compact_slots = slots
    obj = TensorMemoryObj(
        raw_data=full.reshape(-1), metadata=meta, parent_allocator=None
    )
    obj._pd_compact_slots = slots
    return obj


def assemble_two_stages(stage_objs, meta_dtype):
    """stage_objs: list[(stage, MemoryObj)]，按 stage 升序。
    每个 MemoryObj.tensor 形如 [kv_size, local_layers, T, hidden]，
    其中 local_layers 内部排列为 [model_layers..., indexer_layers...]。
    输出：单个 MemoryObj, tensor = [kv_size, total_layers, T, hidden]，
    层排列为 [indexer0..N, model0..N] 两段式（匹配 D 端 vLLM 注册 kv_caches 的段序）。

    D 端 vLLM (GlmMoeDsaForCausalLM) 注册 kv_cache 的实测顺序（ORDER rle）：
    先 78 条 indexer.k_cache (132B)，再 78 条 self_attn.attn (656B)，
    共 156 条、两段式排列。

    P 端 (vllm_tpu/TPU) 的 kv_caches 则是分组排列：
    [MLA0, MLA1, ..., MLA18, indexer0, ..., indexer18]（每 stage）。

    本函数负责将 P 端分组排列的 per-stage 分片重新组装为
    D 端期望的交错排列。

    注意 TensorMemoryObj.tensor property 会做
    ``raw_data[:get_size()].view(dtype).view(shape)``，因此 ``raw_data``
    必须是 1D flat 张量（按 phy_size 字节数）。
    """
    from lmcache_gpu.v1.pp_hetero.manifest import get_manifest

    stage_objs = sorted(stage_objs, key=lambda x: x[0])
    compact = _pd_compact_stage_views(stage_objs)
    if compact is not None:
        return _pd_assemble_compact(compact[0], compact[1], stage_objs[0][1].meta)
    tensors = [o.tensor for _, o in stage_objs]
    # 校验 token/hidden 维一致
    base = tensors[0]
    for t in tensors[1:]:
        assert t.shape[0] == base.shape[0] and t.shape[2:] == base.shape[2:], \
            f"stage shape mismatch {t.shape} vs {base.shape}"

    manifest = get_manifest()
    if manifest is not None and manifest.pp_stage_count > 1:
        # 每个 stage tensor = [model_layers..., indexer_layers...]
        # 先按 model/indexer 分组，拼接成完整的 model 序列和 indexer 序列
        model_parts = []
        indexer_parts = []
        for stage, obj in stage_objs:
            t = obj.tensor
            num_model = manifest.layers_of(stage)
            model_parts.append(t[:, :num_model])
            indexer_parts.append(t[:, num_model:])
        all_model = torch.cat(model_parts, dim=1)      # [kv_size, 78, T, hidden]
        all_indexer = torch.cat(indexer_parts, dim=1)  # [kv_size, 78, T, hidden]
        num_model_total = all_model.size(1)             # 78
        num_indexer_total = all_indexer.size(1)         # 78
        assert num_model_total == num_indexer_total, (
            f"model layers ({num_model_total}) != indexer layers "
            f"({num_indexer_total}), cannot interleave"
        )
        # 交错拼接：[indexer0, model0, indexer1, model1, ...]
        interleaved = [
            all_indexer[:, i:i+1] if i < num_indexer_total else None
            for i in range(num_indexer_total)
        ]
        # D 端 vLLM 注册 kv_caches 的顺序是「先全部 indexer.k_cache，再全部
        # attn(MLA)」两段式（实测 ORDER rle: [['indexer.k_cache', 78],
        # ['attn', 78]]），不是逐层交错。P 端是「先 model 再 indexer」两段式。
        # 因此这里按 D 端的段序拼接：indexer 段在前、model 段在后。
        full = torch.cat([all_indexer, all_model], dim=1)
    else:
        # 非 PP：简单 concat
        full = torch.cat(tensors, dim=1)
    full_shape = full.shape
    # raw_data 必须是 1D flat 张量（与上游 TensorMemoryObj 约定一致）
    raw = full.contiguous().view(torch.uint8).reshape(-1)
    # 复用第一个 stage 的 metadata 结构，仅更新 shape/phy_size
    src_meta = stage_objs[0][1].meta
    full_meta = MemoryObjMetadata(
        shape=full_shape,
        dtype=full.dtype,
        address=0,
        phy_size=raw.numel() * raw.element_size(),
        ref_count=1,
        fmt=src_meta.fmt,
    )
    return TensorMemoryObj(raw_data=raw, metadata=full_meta, parent_allocator=None)