# SPDX-License-Identifier: Apache-2.0
"""D 侧 dim 拼接布局的组装与 GPU scatter（纯 torch，可 CPU 单测）。

布局：每 token 行 = KVCache 行（656B）与 IndexerCache 行（132B）沿
dim(-1) 直接拼接；同 stage 各层再沿 dim 拼成 [T, row]，跨 stage 对象
由 D 侧沿 dim 拼成 [T, Σcontent]。行尾 padding 不入数据。

D 侧两处瞬态拷贝按拼接字节数执行：
  - CPU 组装：各 stage 内容段沿 token 维一次 cat
  - H2D：单次搬运 [T, Σcontent]
层位置映射（每层缓存 kv_caches[j] → 拼接缓冲内字节区间）按 D 端注册序
层宽清单（_PD_LAYER_WIDTHS 序，即 kv_caches 注册序）生成；indexer 末页 scale 从 传输行内 [w-4, w) 取回。
"""

import torch


def split_widths(layer_widths):
    """注册 kv_caches 时保存的各层行宽 → (model_w, idx_w, n_idx, n_model)；
宽度须恰有两档。"""
    distinct = sorted(set(int(w) for w in layer_widths))
    if len(distinct) != 2:
        raise ValueError(f"expect exactly 2 distinct layer widths, got {distinct}")
    idx_w, model_w = distinct
    n_idx = sum(1 for w in layer_widths if int(w) == idx_w)
    n_model = len(layer_widths) - n_idx
    if n_idx != n_model:
        raise ValueError(f"indexer layers {n_idx} != model layers {n_model}")
    return model_w, idx_w, n_idx, n_model


def build_slots(layer_widths, stage_counts):
    """stage_counts = 每 stage model 层数 n_s（indexer 数与 model 相同）。

    返回 (slots, total_bytes)：slots 按 layer_widths 注册序给出各层缓存
    j（kv_caches[j]）→ (拼接缓冲内字节偏移, 行宽)；
    total_bytes = Σ n_s*(model_w+idx_w)。
    """
    model_w, idx_w, _, n_model = split_widths(layer_widths)
    if sum(int(n) for n in stage_counts) != n_model:
        raise ValueError(
            f"stage layer counts {stage_counts} sum != model layers {n_model}"
        )
    idx_segs, model_segs = [], []
    base = 0
    for n_s in stage_counts:
        n_s = int(n_s)
        for l in range(n_s):
            model_segs.append((base + l * model_w, model_w))
        for l in range(n_s):
            idx_segs.append((base + n_s * model_w + l * idx_w, idx_w))
        base += n_s * (model_w + idx_w)
    iters = {idx_w: iter(idx_segs), model_w: iter(model_segs)}
    slots = []
    for w in layer_widths:
        off, seg_w = next(iters[int(w)])
        slots.append((off, seg_w))
    for it in iters.values():
        if next(it, None) is not None:
            raise ValueError("layer width list shorter than segment plan")
    return slots, base


def assemble_compact(stage_views):
    """stage_views：按 stage 升序的 [T, content_s] uint8 视图 → [T, Σcontent]。"""
    if not stage_views:
        raise ValueError("no stage views to assemble")
    t0 = stage_views[0]
    for v in stage_views[1:]:
        if v.shape[0] != t0.shape[0]:
            raise ValueError(f"token count mismatch {v.shape} vs {t0.shape}")
    return torch.cat(stage_views, dim=1)


def scatter_compact(flat_gpu, slots, kv_caches, sm):
    """拼接 [T, Σcontent] GPU 缓冲逐层写入 paged kv_caches。

    每层缓存 j（kv_caches[j]）写入
    ``kv_caches[j].reshape(-1, w)[sm] = flat[:, off:off+w]``。
    Indexer 层（最窄档 w=132）末页不满时，该页的 scale 区
    [bs*(w-4), +4m) 从传输行 [0, m) 的行内 scale 槽取回（P 侧尾块
    scale 平铺约定）。"""
    idx_w = min(w for _, w in slots)
    num_tokens = int(sm.size(0))
    for j, (off, w) in enumerate(slots):
        kc = kv_caches[j]
        if kc is None or isinstance(kc, tuple):
            continue
        dst = kc.reshape(-1, w)
        dst[sm] = flat_gpu[:, off:off + w]
    for j, (off, w) in enumerate(slots):
        if w != idx_w:
            continue
        kc = kv_caches[j]
        if kc is None or isinstance(kc, tuple):
            continue
        block_size = kc.size(1)
        m = num_tokens % block_size
        if m == 0:
            continue
        tail_idx = (sm[-1] // block_size) * (block_size * w) + \
            block_size * (w - 4) + torch.arange(4 * m, device=sm.device)
        kc.reshape(-1)[tail_idx] = flat_gpu[:m, off + w - 4:off + w].reshape(-1)
