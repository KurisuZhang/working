# SPDX-License-Identifier: Apache-2.0
"""assemble_two_stages 紧凑分支集成测试（真实模块链，需 lmcache 环境）。

构造 4 个紧凑 stage obj（TensorMemoryObj + _pd_compact_bytes），验证：
- 紧凑识别与一次 cat 组装（shape [1,1,T,Σcontent]，无零填充）；
- _pd_compact_slots 槽位偏移与 wire 行内布局一致（抽样对齐）；
- bytes 内容 == 各 stage 内容段按槽序拼接。
"""
import sys

import torch

from lmcache_gpu.v1 import patch_pd_backend as ppb
from lmcache_gpu.v1.pp_hetero import d_assembler
from lmcache_gpu.v1.pp_hetero.compact_d2d import build_slots
from lmcache.v1.memory_management import TensorMemoryObj, MemoryObjMetadata

MODEL_W, IDX_W = 656, 132
STAGES = [19, 20, 20, 19]
N = sum(STAGES)
WIDTHS = [IDX_W] * N + [MODEL_W] * N
ROW = max(STAGES) * (MODEL_W + IDX_W)
T = BS * 3 + 17 if (BS := 64) else 0


class _FakeManifest:
    pp_stage_count = len(STAGES)

    def layers_of(self, stage):
        return STAGES[stage]


def main():
    ppb._PD_LAYER_WIDTHS[:] = WIDTHS
    ppb._PD_BLOCK_SIZE = BS
    import lmcache_gpu.v1.pp_hetero.manifest as manifest_mod
    manifest_mod._MANIFEST = _FakeManifest()

    g = torch.Generator().manual_seed(7)
    stage_objs = []
    for s, n_s in enumerate(STAGES):
        rows = torch.randint(0, 200, (T, ROW), dtype=torch.uint8, generator=g)
        meta = MemoryObjMetadata(
            shape=torch.Size([1, 1, T, ROW]), dtype=torch.uint8,
            address=0, phy_size=T * ROW, ref_count=1,
        )
        obj = TensorMemoryObj(raw_data=rows.reshape(-1), metadata=meta,
                              parent_allocator=None)
        obj._pd_compact_bytes = T * ROW
        stage_objs.append((s, obj))

    full = d_assembler.assemble_two_stages(stage_objs, torch.uint8)
    slots = getattr(full, "_pd_compact_slots", None)
    assert slots is not None, "compact branch not taken"
    assert tuple(full.meta.shape) == (1, 1, T, N * (MODEL_W + IDX_W)), \
        full.meta.shape

    flat = full.tensor[0, 0]
    slots_plan, total = build_slots(WIDTHS, STAGES)
    assert slots == slots_plan
    # 抽样：每 stage 首末 model/indexer 槽位字节 == wire 行内对应段
    # （槽位偏移为 cat 内全局偏移，wire 取该 stage 自身行内的局部偏移）
    idx_i = mod_i = 0
    for s, n_s in enumerate(STAGES):
        for l in (0, n_s - 1):
            m_off = l * MODEL_W
            i_off = n_s * MODEL_W + l * IDX_W
            j_mod = N + mod_i + l
            j_idx = idx_i + l
            wire = stage_objs[s][1].raw_data.reshape(T, ROW)
            for j, off, w, w_off in ((j_mod, slots[j_mod][0], MODEL_W, m_off),
                                     (j_idx, slots[j_idx][0], IDX_W, i_off)):
                got = flat[:, off:off + w]
                want = wire[:, w_off:w_off + w]
                assert torch.equal(got, want), (
                    f"stage={s} l={l} slot j={j} slot_off={off} wire_off={w_off} "
                    f"ndiff={(got.int() - want.int()).abs().sum().item()}")
        mod_i += n_s
        idx_i += n_s
    print(f"assemble OK: shape={tuple(full.meta.shape)} slots={len(slots)} "
          f"total={total}B/token (宽格式 {2 * N * MODEL_W}B/token)")
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
