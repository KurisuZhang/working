import torch
from lmcache.v1.memory_management import TensorMemoryObj, MemoryObjMetadata

from lmcache_gpu.v1.pp_hetero.compact_layout import (
    CompactLayout,
    get_compact_layout,
)
from lmcache_gpu.v1.pp_hetero.compact_ops import (
    assemble_compact,
    build_slots,
    split_widths,
)
from lmcache_gpu.v1.pp_hetero.manifest import get_manifest


def compact_row_total():
    """计算拼装后每 token 行的总内容宽(字节).

    输出: int 字节数(GLM-5.3 = 78*656+21*132 = 53,940); manifest 或
    角色表未就绪时返回 None(调用方退回 cat 路径)."""
    layout = get_compact_layout()
    manifest = get_manifest()
    if manifest is None or not layout.widths:
        return None
    stage_counts = [
        (manifest.layers_of(s),
         manifest.indexer_layers_of(
             s, indexer_types=layout.indexer_types()))
        for s in range(manifest.pp_stage_count)
    ]
    _, total = build_slots(layout.widths, stage_counts, layout.get_roles())
    return total


def _pd_compact_stage_views(stage_objs):
    """校验各 stage 对象是否为 compact 传输格式, 并切出内容区视图.

    输入: stage_objs = list[(stage, MemoryObj)], 每个 obj 是 P 侧存的
    一个 chunk 的本 stage 分片, 原始字节形如 [1, 1, T, 13780] uint8
    (T = 本 chunk token 数, 行宽 = 各 stage 内容宽最大值, GLM-5.3
    为 13,780; 每 token 一行 = [model 段][indexer 段][padding]).

    输出: (views, stage_counts) 或 None(任一对象不是 compact 格式).
    - views: list, 按 stage 升序每个 stage 一个元素, 元素为
      [T, content_s] uint8 只读视图(零拷贝, 源就是 mooncake 接收
      缓冲/fs 截断 buffer). content_s 是本 stage 的行内内容宽
      (GLM-5.3 stage0 = 18*656+6*132 = 12,600, 其余 stage =
      20*656+5*132 = 13,780), 行尾 padding 已切掉.
    - stage_counts: list, 按 stage 升序每个 stage 一个
      (model 层数, indexer 层数) 二元组, 来自 manifest,
      供 build_slots 生成分段计划.

    识别依据(按序):
    1. get 边界 记录的 _pd_compact_bytes(mooncake 路径);
    2. raw 字节数整除 传输行宽(pp_aware 已截断改形的 obj).
    """
    layout = get_compact_layout()
    row = layout.row_bytes()
    if not (layout.widths and row):
        return None
    manifest = get_manifest()
    if manifest is None or manifest.pp_stage_count <= 1:
        return None
    # 生产路径角色表必选: split_widths 内部对 None/长度错配 fail-fast
    roles = layout.get_roles()
    stage_counts = [
        (manifest.layers_of(s),
         manifest.indexer_layers_of(
             s, indexer_types=layout.indexer_types()))
        for s in range(manifest.pp_stage_count)
    ]
    model_w, idx_w, _, _ = split_widths(layout.widths, roles)
    views, n_tokens = [], None
    for stage, obj in stage_objs:
        t = CompactLayout.get_raw(obj)
        if t is None:
            return None
        br = int(getattr(obj, "_pd_compact_bytes", 0) or 0)
        if br <= 0:
            # fallback: pp_aware 已按 [1,1,nt,row] 截断改形的 obj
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
        # GLM-5.3: content = n_model*model_w + n_idx*idx_w(两者不等)
        n_model, n_idx = stage_counts[stage]
        content = n_model * model_w + n_idx * idx_w
        if content > row:
            return None
        views.append(t.reshape(-1)[:br].reshape(nt, row)[:, :content])
    if n_tokens is None:
        return None
    return views, stage_counts


def _pd_assemble_compact(views, stage_counts, src_meta, roles=None, dest=None):
    """把各 PP stage 的内容视图拼成一个完整 KV 对象(沿行宽方向 cat).

    输入:
    - views: _pd_compact_stage_views 的产物, list[ [T, content_s] uint8
      视图 ] 按 stage 升序(GLM-5.3 为 4 个: 12,600 + 13,780*3).
    - stage_counts: list[ (model 层数, indexer 层数) ] 按 stage 升序.
    - roles: list[str], 每个 kv_caches 注册槽位的层角色, 取值
      "model"(MLA 宽层) 或 "indexer"(indexer 窄层), 下标 j 对应
      kv_caches[j](register_kv_caches 时按层名推导).
    - src_meta: 源对象的 metadata(新 meta 继承其 fmt).
    - dest: 可选的 1D uint8 目的地缓冲(pinned), 字节数须 >= T*total;
      给定时逐 stage 窄切片 copy_(避免 torch.cat 的整块新分配,
      且源/目的均为 pinned 时拷贝带宽远高于 cat 到 pageable).

    输出: 单个 TensorMemoryObj, tensor = [1, 1, T, sum(content)] uint8
    (GLM-5.3 = 78*656+21*132 = 53,940, 无 padding); 同时生成层位置
    映射 slots = [(off, w), ...]-D 侧第 j 层缓存 kv_caches[j] 的数据
    在拼好行内的字节区间 [off, off+w).

    组装方式: dest 未给时一次 torch.cat 把各 stage 视图沿 dim=1 拼接,
    即每个 token 行按 [stage0 内容段 | stage1 内容段 | stage2 | stage3]
    首尾相接; dest 给定时按同样布局分段 copy_ 进目的地.
    slots 按角色迭代器从对应段取槽(见 build_slots).

    slots/roles 同时挂在 meta 与 obj 上: leader 留在 GPU 上的拼接后
    KV 数据替换(_broadcast_or_receive_memory_objs 的 TensorMemoryObj
    拷贝)中原样引用, obj 直传路径则读 obj 属性. scatter 侧
    (dsa_aware_to_gpu)按 slots 单次 H2D + 逐层写入, 按角色分类,
    不再按行宽猜测层角色."""
    slots, total = build_slots(
        get_compact_layout().widths, stage_counts, roles)
    if dest is None:
        full = assemble_compact(views)
    else:
        if dest.dtype != torch.uint8 or dest.dim() != 1:
            raise ValueError(
                f"assemble dest must be 1D uint8, got {dest.dtype} "
                f"{tuple(dest.shape)}")
        n_tokens = views[0].size(0)
        if dest.numel() < n_tokens * total:
            raise ValueError(
                f"assemble dest too small: {dest.numel()} < "
                f"{n_tokens}x{total}")
        full = dest[: n_tokens * total].view(n_tokens, total)
        # 逐 stage 把内容视图拷到行内对应列段(与 cat(dim=1) 等价布局)
        off = 0
        for v in views:
            full[:, off: off + v.size(1)].copy_(v)
            off += v.size(1)
    assert full.size(1) == total
    meta = MemoryObjMetadata(
        shape=torch.Size([1, 1, full.size(0), total]),
        dtype=torch.uint8,
        address=0,
        phy_size=full.numel(),
        ref_count=1,
        fmt=src_meta.fmt,
    )
    # 层位置映射同时记录在 meta 与 obj 上: leader 留在 GPU 上的拼接后 KV 数据
    # 替换(_broadcast_or_receive_memory_objs 的 TensorMemoryObj 拷贝)中原
    # 样引用, obj 直传路径则读 obj 属性.
    meta._pd_compact_slots = slots
    if roles is not None:
        meta._pd_compact_roles = list(roles)
    obj = TensorMemoryObj(
        raw_data=full.reshape(-1), metadata=meta, parent_allocator=None
    )
    obj._pd_compact_slots = slots
    if roles is not None:
        obj._pd_compact_roles = list(roles)
    return obj


def assemble_pp_stages(stage_objs, meta_dtype, dest=None):
    """多 stage 对象拼装

    输入: stage_objs = list[(stage, MemoryObj)] 按 stage 升序, 每个对象
    为 [1, 1, T, row_bytes] 行式拼接格式(每 token 一行 = [model 段]
    [indexer 段][padding], P 侧统一满行写; row = 各 stage 内容宽最大值).
    dest = 可选 1D uint8 pinned 目的地缓冲(见 _pd_assemble_compact).
    输出: [1, 1, T, sum(content)] 的单个 MemoryObj, 携带 slots/roles
    层位置映射(供 dsa_aware_to_gpu 单次 H2D + 逐层 scatter).

    仅支持 compact 路径(GLM-5/5.3 生产): 非 compact 对象(旧栈等层对
    布局 [kv_size, local_layers, T, hidden])直接报错, 不做静默兼容.

    D 端 vLLM (GlmMoeDsaForCausalLM) 注册 kv_cache 的实测顺序(ORDER rle)
    为两段式: 先全部 indexer.k_cache, 再全部 self_attn.attn(MLA).
    层数按模型而异: GLM-5(等层对) 78 + 78 = 156 条;
    GLM-5.3 是 78 model + 21 indexer = 99 条.

    P 端 (vllm_tpu/TPU) 的 kv_caches 则是分组排列(每 stage):
    [MLA0, MLA1, ..., MLA_n, indexer0, ..., indexer_m].

    两侧注册列表整体排列不同不影响本拼装: slots 由 build_slots 按各侧
    角色表从对应段迭代器取槽(层位置映射见 compact_ops.build_slots).

    注意 TensorMemoryObj.tensor property 会做
    ``raw_data[:get_size()].view(dtype).view(shape)``, 因此 ``raw_data``
    必须是 1D flat 张量(按 phy_size 字节数).
    """
    stage_objs = sorted(stage_objs, key=lambda x: x[0])
    compact = _pd_compact_stage_views(stage_objs)
    if compact is None:
        raise RuntimeError(
            "assemble_pp_stages: stage objs are not in compact wire "
            "format ([1,1,T,row] per stage; roles/widths registered?). "
            "Legacy layered layout [kv_size, local_layers, T, hidden] "
            "is no longer supported")
    return _pd_assemble_compact(
        compact[0], compact[1], stage_objs[0][1].meta,
        roles=get_compact_layout().get_roles(), dest=dest)