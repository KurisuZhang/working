# SPDX-License-Identifier: Apache-2.0
"""D 侧 dim 拼接布局的组装与 GPU scatter.

布局: 每 token 行 = KVCache 行(656B)与 IndexerCache 行(132B)沿
dim(-1) 直接拼接; 同 stage 各层再沿 dim 拼成 [T, row], 跨 stage 对象
由 D 侧沿 dim 拼成 [T, sum(content)]. 行尾 padding 不入数据.

D 侧两处瞬态拷贝按拼接字节数执行:
  - CPU 组装: 各 stage 内容段沿 token 维一次 cat
  - H2D: 单次搬运 [T, sum(content)]
层位置映射(每层缓存 kv_caches[j] -> 拼接缓冲内字节区间)按 D 端注册序.
"""

import torch


def split_widths(layer_widths, roles=None):
    """从各层行宽提取两档布局参数并做校验, 供后续分段/拼装使用.

    roles 与 widths 数量错配, 任一角色组内行宽不单一(混宽), (无
    roles 时)行宽不是恰好两档, 均抛 ValueError(fail-fast).
    GLM-5.3 中 n_idx(21) != n_model(78) 是合法状态(indexer 只在
    full 层).

    输入:
    - layer_widths: list[int], D 侧注册序的每层行宽
      (kv_caches[j].shape[-1]); GLM-5.3 = 21 个 132 + 78 个 656,
      共 99 项.
    - roles: list[str], 层名角色表, 每项 "model" 或 "indexer",
      下标 j 对应 layer_widths[j] / kv_caches[j]; None 时按行宽
      两档划分(仅旧单测兼容, 窄档视为 indexer).

    输出: (model_w, idx_w, n_model, n_idx) = 各角色组行宽与层数;
    GLM-5.3 = (656, 132, 78, 21).
    """
    if roles is not None:
        if len(roles) != len(layer_widths):
            raise ValueError(
                f"roles count {len(roles)} != layer widths "
                f"{len(layer_widths)}")
        model_ws = {int(w) for w, r in zip(layer_widths, roles)
                    if r == "model"}
        idx_ws = {int(w) for w, r in zip(layer_widths, roles)
                  if r == "indexer"}
        if len(model_ws) != 1 or len(idx_ws) != 1:
            raise ValueError(
                f"role groups must have uniform width, "
                f"model={model_ws} indexer={idx_ws}")
        model_w = model_ws.pop()
        idx_w = idx_ws.pop()
        n_idx = sum(1 for r in roles if r == "indexer")
        n_model = len(roles) - n_idx
        return model_w, idx_w, n_model, n_idx
    distinct = sorted(set(int(w) for w in layer_widths))
    if len(distinct) != 2:
        raise ValueError(f"expect exactly 2 distinct layer widths, got {distinct}")
    idx_w, model_w = distinct
    n_idx = sum(1 for w in layer_widths if int(w) == idx_w)
    n_model = len(layer_widths) - n_idx
    return model_w, idx_w, n_model, n_idx


def build_slots(layer_widths, stage_counts, roles=None):
    """生成"层 -> 拼接行内字节区间"映射表(排序核心, 不搬数据):
    D 侧第 j 层缓存的数据在拼好 token 行内占 [off, off+w), scatter
    与回读探针都按它定位. 段计划只由 stage_counts 决定(与注册序
    无关), 槽位按 roles 从对应段的迭代器依次取, 因此两侧注册列表
    整体排列不同仍落到同一份行布局. 层数计数不符/迭代器不恰好
    耗尽均 ValueError(fail-fast).

    输入:
    - layer_widths: list[int], D 侧注册序的每层行宽
      (kv_caches[j].shape[-1]); GLM-5.3 = 21 个 132 + 78 个 656.
    - stage_counts: list[(n_model, n_idx)], 每 stage 的
      (model 层数, indexer 层数), 来自 manifest; GLM-5.3 =
      [(18,6), (20,5), (20,5), (20,5)]; 传纯整数列表兼容
      GLM-5 等层对(indexer 数 = model 数).
    - roles: list[str], 层名角色表(下标对齐 layer_widths);
      None 时按行宽两档分配(仅旧单测兼容).

    输出: (slots, total_bytes)
    - slots: list[(off, w)], 按 D 侧注册序, 第 j 项 =
      kv_caches[j] 在拼接缓冲内的 (字节偏移, 行宽).
    - total_bytes: int, 各 stage 内容宽之和;
      GLM-5.3 = 53,940 (= 78*656 + 21*132).
    """
    model_w, idx_w, _, _ = split_widths(layer_widths, roles)

    def to_pair(c):
        if isinstance(c, (tuple, list)):
            return int(c[0]), int(c[1])
        n = int(c)
        return n, n  # GLM-5 等层对

    pairs = [to_pair(c) for c in stage_counts]
    if roles is not None and len(roles) == len(layer_widths):
        n_model_total = sum(1 for r in roles if r == "model")
        n_idx_total = sum(1 for r in roles if r == "indexer")
    elif roles is not None:
        raise ValueError(
            f"roles count {len(roles)} != layer widths {len(layer_widths)}")
    else:
        n_model_total = sum(1 for w in layer_widths if int(w) == model_w)
        n_idx_total = sum(1 for w in layer_widths if int(w) == idx_w)
    if sum(p[0] for p in pairs) != n_model_total:
        raise ValueError(
            f"stage model counts {[p[0] for p in pairs]} sum != "
            f"model layers {n_model_total}")
    if sum(p[1] for p in pairs) != n_idx_total:
        raise ValueError(
            f"stage indexer counts {[p[1] for p in pairs]} sum != "
            f"indexer layers {n_idx_total}")

    model_segs, idx_segs = [], []
    base = 0
    for n_model, n_idx in pairs:
        for l in range(n_model):
            model_segs.append((base + l * model_w, model_w))
        base += n_model * model_w
        for l in range(n_idx):
            idx_segs.append((base + l * idx_w, idx_w))
        base += n_idx * idx_w
    if roles is not None and len(roles) == len(layer_widths):
        iters = {"indexer": iter(idx_segs), "model": iter(model_segs)}
        slots = []
        for r in roles:
            off, seg_w = next(iters[r])
            slots.append((off, seg_w))
    else:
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
    """把各 stage 的内容视图沿行宽方向一次 cat 成完整缓冲: 每个
    token 行变为 [stage0 内容段 | stage1 | stage2 | stage3] 首尾
    相接(无 padding), 供后续单次 H2D 上 GPU. 视图列表为空或各
    视图 token 数不一致均 ValueError.

    输入:
    - stage_views: list[Tensor], 按 stage 升序的 [T, content_s]
      uint8 视图(_pd_compact_stage_views 产物, 零拷贝);
      GLM-5.3 = 4 个: [T, 12,600] + 3 个 [T, 13,780].

    输出: Tensor, [T, sum(content_s)] uint8, 一次 torch.cat(dim=1)
    的真实拷贝; GLM-5.3 = [T, 53,940].
    """
    if not stage_views:
        raise ValueError("no stage views to assemble")
    t0 = stage_views[0]
    for v in stage_views[1:]:
        if v.shape[0] != t0.shape[0]:
            raise ValueError(f"token count mismatch {v.shape} vs {t0.shape}")
    return torch.cat(stage_views, dim=1)


def sm_is_contiguous(sm) -> bool:
    """判断 sm(token 顺序的页槽号)是否为一段连续递增区间.

    vLLM 的块分配器对请求前缀通常给连续块, sm 常呈 [s0, s0+T) 的一段.
    输入: sm([T] int 张量). 输出: bool(元素数 <= 1 视为连续).
    判定要一次 device sync, 在本已阻塞的 H2D 之后代价可忽略,
    不适合流水线化路径."""
    if sm.numel() <= 1:
        return True
    return bool(torch.all(sm[1:] - sm[:-1] == 1).item())


def scatter_contiguous(flat_gpu, slots, kv_caches, s0, num_tokens,
                        roles, idx_scale_w):
    """sm 连续区间时 scatter_compact 的快路径.

    逐层 index_put 退化为连续切片拷贝: model 层平面视图行(块号*bs+页内
    偏移)在连续区间下跨页连续, 每层一次带 stride 的 copy_; indexer 层
    k/scale 行在页内连续(k 行位于 page*(bs*w/k_w)+q, scale 行位于
    page*(bs*w/idx_scale_w)+bs*k_w/idx_scale_w+q), 每个(层, 页)段各一次
    拷贝.

    输入: flat_gpu [T, sum(content)]; slots; kv_caches; s0(首槽号, host
    整数); num_tokens; roles(None 时按行宽判角色, 与慢路径一致);
    idx_scale_w.
    输出: 无返回值, 原地写 kv_caches, 字节与慢路径完全一致."""
    if roles is not None:
        is_idx = [r == "indexer" for r in roles]
    else:
        idx_w = min(w for _, w in slots)
        is_idx = [w == idx_w for _, w in slots]
    for j, (off, w) in enumerate(slots):
        kc = kv_caches[j]
        if kc is None or isinstance(kc, tuple):
            continue
        bs = kc.size(1)
        if not is_idx[j]:
            kc.reshape(-1, w)[s0 : s0 + num_tokens].copy_(
                flat_gpu[:, off : off + w])
            continue
        k_w = w - idx_scale_w
        if k_w <= 0:
            raise ValueError(
                f"indexer width {w} <= scale width {idx_scale_w}")
        k_rpp = bs * w // k_w
        s_units = bs * w // idx_scale_w
        s_base = bs * k_w // idx_scale_w
        pos = 0
        while pos < num_tokens:
            page, q0 = divmod(s0 + pos, bs)
            n = min(bs - q0, num_tokens - pos)
            kc.reshape(-1, k_w)[page * k_rpp + q0:
                                page * k_rpp + q0 + n].copy_(
                flat_gpu[pos : pos + n, off : off + k_w])
            kc.reshape(-1, idx_scale_w)[page * s_units + s_base + q0:
                                        page * s_units + s_base + q0 + n].copy_(
                flat_gpu[pos : pos + n, off + k_w : off + w])
            pos += n



def scatter_compact(flat_gpu, slots, kv_caches, sm, roles=None, *, idx_scale_w):
    """把拼好的 GPU 缓冲逐层原地写回 D 侧 paged kv_caches: model 层
    页内每 token 一条完整语义行直写; indexer 层按页内平面布局把语义
    [k|scale] 拆写到 k 区/scale 区两个对齐视图. 满页覆盖全页, 部分
    页(末页 m 个有效 token)只覆盖有效区 [0, m*k_w) 与
    [bs*k_w, bs*k_w+m*idx_scale_w), 页内垃圾区不写(读取方按
    context_lens 只读有效区). roles/slots 数量错配, idx_scale_w
    非正整数, indexer 层 w <= idx_scale_w 均 ValueError.

    输入:
    - flat_gpu: Tensor, [T, sum(content)] uint8, 已上 GPU 的拼接
      缓冲(dsa_aware_to_gpu 单次 H2D 产物); GLM-5.3 = [T, 53,940].
    - slots: list[(off, w)], 层位置映射(build_slots 产物, 注册序
      对齐 kv_caches).
    - kv_caches: list[Tensor|None|tuple], D 侧注册序 paged cache,
      元素形如 [block_num, bs, w](GLM-5.3 model 层 [nb,64,656],
      indexer 层 [nb,64,132]); None/tuple 元素跳过.
    - sm: Tensor, [T] int, 本 chunk 各 token 的页槽号
      (slot = 块号*bs + 页内偏移; sm//bs=块号, sm%bs=页内偏移).
    - roles: list[str], 层名角色表(注册序对齐 slots/kv_caches);
      None 时按行宽两档(行宽 == min 视为 indexer, 仅旧单测).
    - idx_scale_w: int, keyword-only 必传, indexer 行内 scale 区宽;
      由调用方推导 = 实测 idx_w - config index_head_dim
      (GLM-5.3 = 132-128 = 4), 无合法默认值.

    输出: 无返回值, 原地写 kv_caches.

    页内布局与索引公式(与 P 侧 gather 互为镜像, k_w = w - idx_scale_w):
      model 层:   reshape(-1, w)[sm] = flat[:, off:off+w]
      indexer 层: k 区 [0, bs*k_w) 连排 + scale 区 [bs*k_w, bs*w)
        连排, 两个对齐视图分别写:
        k     -> reshape(-1, k_w)         行 = 块号*(bs*w/k_w) + 页内偏移
        scale -> reshape(-1, idx_scale_w) 行 = 块号*(bs*w/idx_scale_w)
                 + bs*k_w/idx_scale_w + 页内偏移
    """
    if roles is not None and len(roles) != len(slots):
        raise ValueError(
            f"roles count {len(roles)} != slots count {len(slots)}")
    if not isinstance(idx_scale_w, int) or idx_scale_w <= 0:
        raise ValueError(f"idx_scale_w must be positive, got {idx_scale_w}")
    # contiguous-sm fast path: when sm is one run [s0, s0+T) the
    # per-layer index_put launches degenerate to contiguous slice
    # copies (see scatter_contiguous); the gate costs one device sync,
    # free on this post-H2D (already blocking) path.
    if sm_is_contiguous(sm):
        scatter_contiguous(flat_gpu, slots, kv_caches,
                            int(sm[0].item()), sm.size(0),
                            roles, idx_scale_w)
        return
    idx_w = min(w for _, w in slots) if roles is None else None
    for j, (off, w) in enumerate(slots):
        kc = kv_caches[j]
        if kc is None or isinstance(kc, tuple):
            continue
        is_indexer = (roles[j] == "indexer") if roles is not None \
            else (w == idx_w)
        if is_indexer:
            # indexer 层: 语义 [k|scale] 拆写到平面布局
            bs = kc.size(1)
            k_w = w - idx_scale_w
            if k_w <= 0:
                raise ValueError(
                    f"indexer width {w} <= scale width {idx_scale_w}")
            k_rows = bs * w // k_w
            k_idx = (sm // bs) * k_rows + (sm % bs)
            kc.reshape(-1, k_w)[k_idx] = flat_gpu[:, off:off + k_w]
            s_units = bs * w // idx_scale_w
            s_idx = (sm // bs) * s_units \
                + (bs * k_w // idx_scale_w) + (sm % bs)
            kc.reshape(-1, idx_scale_w)[s_idx] = \
                flat_gpu[:, off + k_w:off + w]
        else:
            # model 层: 整行语义行直写
            dst = kc.reshape(-1, w)
            dst[sm] = flat_gpu[:, off:off + w]
