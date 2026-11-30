# SPDX-License-Identifier: Apache-2.0
"""紧凑两段式组装 + scatter 与旧宽格式管线的逐字节等价测试（CPU）。

旧管线 = get 边界宽解包（_pd_make_wide_obj 镜像）→ 宽两段式 assemble
（[indexer 段][model 段] cat）→ dsa_aware_to_gpu 宽路径镜像（整块
"H2D" + per-layer 行 scatter + Phase-4 尾块 scale）。
新管线 = compact_d2d.build_slots / assemble_compact / scatter_compact。
断言：两管线写出的 D 侧 paged caches 逐字节相等。
"""
import importlib.util
import os
import sys

import torch


def _load_compact_d2d():
    """优先包导入；包不可用时按文件路径直接加载（compact_d2d 仅依赖 torch）。"""
    try:
        from lmcache_gpu.v1.pp_hetero import compact_d2d
        return compact_d2d
    except Exception:
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "..", "v1", "pp_hetero", "compact_d2d.py")
        spec = importlib.util.spec_from_file_location("compact_d2d", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


compact_d2d = _load_compact_d2d()
assemble_compact = compact_d2d.assemble_compact
build_slots = compact_d2d.build_slots
scatter_compact = compact_d2d.scatter_compact
split_widths = compact_d2d.split_widths

MODEL_W, IDX_W = 656, 132
STAGES = [19, 20, 20, 19]
BS = 64
ROW = max(STAGES) * (MODEL_W + IDX_W)  # 15760
WIDTHS = [IDX_W] * sum(STAGES) + [MODEL_W] * sum(STAGES)


def make_wire(t_tokens, seed):
    """每 stage 紧凑 wire [T, ROW]：内容段随机，padding 段随机（应被忽略），
    行内自带内容（含 indexer 行 [128,132) scale 槽，供尾块平铺读取）。"""
    g = torch.Generator().manual_seed(seed)
    rows = []
    for n_s in STAGES:
        content = n_s * (MODEL_W + IDX_W)
        body = torch.randint(0, 200, (t_tokens, content),
                             dtype=torch.uint8, generator=g)
        pad = torch.randint(0, 200, (t_tokens, ROW - content),
                            dtype=torch.uint8, generator=g)
        rows.append(torch.cat([body, pad], dim=1))
    return rows


def old_wide_unpack(stage_rows, t_tokens):
    """_pd_make_wide_obj 镜像：每 stage → [1, 2*n_s, T, 656]。"""
    m = t_tokens % BS
    wides = []
    for rows in stage_rows:
        n_s = len(rows) and STAGES[len(wides)]
        m_bytes = n_s * MODEL_W
        dst = torch.zeros(1, 2 * n_s, t_tokens, MODEL_W, dtype=torch.uint8)
        for l in range(n_s):
            dst[0, l, :, :] = rows[:, l * MODEL_W:(l + 1) * MODEL_W]
        for l in range(n_s):
            dst[0, n_s + l, :, :IDX_W] = rows[
                :, m_bytes + l * IDX_W:m_bytes + (l + 1) * IDX_W]
        if m != 0:
            for l in range(n_s):
                seg = rows[:m, m_bytes + l * IDX_W + IDX_W - 4:
                           m_bytes + l * IDX_W + IDX_W].reshape(-1)
                dst[0, n_s + l, t_tokens - 1,
                    IDX_W:IDX_W + seg.numel()] = seg
        wides.append(dst)
    return wides


def old_assemble(wides):
    """旧宽两段式 assemble：[indexer 全 stage][model 全 stage]。"""
    all_idx = torch.cat([w[:, n_s:] for w, n_s in zip(wides, STAGES)], dim=1)
    all_mod = torch.cat([w[:, :n_s] for w, n_s in zip(wides, STAGES)], dim=1)
    return torch.cat([all_idx, all_mod], dim=1)  # [1, 2N, T, 656]


def old_scatter(full, t_tokens, slots, nb):
    """dsa_aware_to_gpu 宽路径镜像（含 Phase-4 尾块 scale）。"""
    caches = [torch.zeros(nb, BS, w, dtype=torch.uint8) for w in WIDTHS]
    all_gpu = full[0, :len(WIDTHS), :t_tokens, :]
    for li, w in enumerate(WIDTHS):
        caches[li].reshape(-1, w)[slots] = all_gpu[li, :, :w]
    m = t_tokens % BS
    if m != 0:
        for li, w in enumerate(WIDTHS):
            if w != IDX_W:
                continue
            tail_idx = (slots[-1] // BS) * (BS * IDX_W) + \
                BS * (IDX_W - 4) + torch.arange(4 * m)
            caches[li].reshape(-1)[tail_idx] = all_gpu[
                li, t_tokens - 1, IDX_W:IDX_W + 4 * m]
    return caches


def new_pipeline(stage_rows, t_tokens, slots, nb):
    views = []
    for rows, n_s in zip(stage_rows, STAGES):
        content = n_s * (MODEL_W + IDX_W)
        views.append(rows[:, :content])
    slots_plan, total = build_slots(WIDTHS, STAGES)
    flat = assemble_compact(views)
    assert flat.size(1) == total
    caches = [torch.zeros(nb, BS, w, dtype=torch.uint8) for w in WIDTHS]
    scatter_compact(flat, slots_plan, caches, slots)
    return caches, flat, slots_plan


def check_slots_against_old_layout():
    """build_slots 的槽位偏移须与旧 assemble 层序逐层对应。"""
    model_w, idx_w, n_idx, n_mod = split_widths(WIDTHS)
    assert (model_w, idx_w) == (MODEL_W, IDX_W)
    assert n_idx == n_mod == sum(STAGES)
    slots, total = build_slots(WIDTHS, STAGES)
    assert total == sum(STAGES) * (MODEL_W + IDX_W)
    # 逐槽位重推旧路径源偏移
    base = 0
    idx_iter, mod_iter = [], []
    for n_s in STAGES:
        for l in range(n_s):
            mod_iter.append(base + l * MODEL_W)
        for l in range(n_s):
            idx_iter.append(base + n_s * MODEL_W + l * IDX_W)
        base += n_s * (MODEL_W + IDX_W)
    ii = jj = 0
    for j, w in enumerate(WIDTHS):
        off = slots[j][0]
        if w == IDX_W:
            assert (off, w) == (idx_iter[ii], IDX_W), (j, off)
            ii += 1
        else:
            assert (off, w) == (mod_iter[jj], MODEL_W), (j, off)
            jj += 1
    print(f"slots OK: n={len(slots)} total={total}B/token")


def run_case(t_tokens, seed):
    nb = (t_tokens + BS - 1) // BS + 1
    g = torch.Generator().manual_seed(seed + 1)
    slots = torch.randperm(nb * BS, generator=g)[:t_tokens]
    stage_rows = make_wire(t_tokens, seed)

    wides = old_wide_unpack(stage_rows, t_tokens)
    old_caches = old_scatter(old_assemble(wides), t_tokens, slots, nb)
    new_caches, flat, _ = new_pipeline(stage_rows, t_tokens, slots, nb)

    assert flat.numel() == t_tokens * sum(STAGES) * (MODEL_W + IDX_W)
    for li, (a, b) in enumerate(zip(old_caches, new_caches)):
        assert torch.equal(a, b), f"T={t_tokens} layer {li} ({WIDTHS[li]}B) mismatch"
    print(f"T={t_tokens:5d} m={t_tokens % BS:2d} OK "
          f"(old {old_assemble(wides).numel()}B -> new {flat.numel()}B "
          f"transient bytes, -{100 - 100 * flat.numel() // old_assemble(wides).numel()}%)")


def main():
    torch.manual_seed(0)
    check_slots_against_old_layout()
    run_case(BS * 3 + 17, 1)   # 末页不满（m=17）
    run_case(BS * 16, 2)       # 整页（m=0，8K 场景每 chunk 形态）
    run_case(BS, 3)            # 单页
    run_case(17, 4)            # 不足一页
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
