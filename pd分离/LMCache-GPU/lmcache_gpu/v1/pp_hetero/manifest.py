import os
from dataclasses import dataclass
from typing import Dict, Tuple
from vllm.distributed.utils import get_pp_indices

@dataclass
class PPStageManifest:
    pp_stage_count: int
    num_total_layers: int
    ranges: Dict[int, Tuple[int, int]]   # stage -> (layer_start, layer_end)

    def layers_of(self, stage: int) -> int:
        s, e = self.ranges[stage]
        return e - s

_MANIFEST: PPStageManifest = None

def build_and_validate_manifest(num_total_layers: int,
                                pp_stage_count: int) -> PPStageManifest:
    ranges = {}
    for stage in range(pp_stage_count):
        ranges[stage] = get_pp_indices(num_total_layers, stage, pp_stage_count)
    # 校验：连续、无重叠、覆盖 [0, num_total_layers)
    covered = sorted(ranges.values())
    assert covered[0][0] == 0
    assert covered[-1][1] == num_total_layers
    for i in range(1, len(covered)):
        assert covered[i][0] == covered[i-1][1], f"gap/overlap in {covered}"
    return PPStageManifest(pp_stage_count, num_total_layers, ranges)

def init_manifest_from_env(num_total_layers: int) -> PPStageManifest:
    global _MANIFEST
    cnt = int(os.environ.get("PP_STAGE_COUNT", "1"))
    _MANIFEST = build_and_validate_manifest(num_total_layers, cnt) if cnt > 1 else None
    return _MANIFEST

def get_manifest() -> PPStageManifest:
    return _MANIFEST