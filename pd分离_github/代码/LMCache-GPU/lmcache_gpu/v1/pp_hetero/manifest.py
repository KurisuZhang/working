import os
from dataclasses import dataclass
from typing import Dict, Tuple
from vllm.distributed.utils import get_pp_indices


@dataclass
class PPStageManifest:
    """Read-only description of the P-side PP layer partition.

    Attributes:
    - pp_stage_count: number of PP stages (4 in production).
    - num_total_layers: whole-model layer count (78 for GLM-5.3).
    - ranges: stage -> (layer_start, layer_end); each stage runs the
      layers of its range (PP partition [18, 20, 20, 20]).
    """

    pp_stage_count: int
    num_total_layers: int
    ranges: Dict[int, Tuple[int, int]]
    # stage -> (layer_start, layer_end)

    def layers_of(self, stage: int) -> int:
        """Model layer count of one stage.

        Input: stage (int). Output: layer_start - layer_end of the
        range (18 for stage 0 of GLM-5.3)."""
        s, e = self.ranges[stage]
        return e - s

    def indexer_layers_of(self, stage: int, indexer_types=None) -> int:
        """Standalone indexer-cache layer count of one stage.

        GLM-5.3 shared layers reuse the nearest full layer's result in
        the same stage, so only full layers have a standalone cache.

        Inputs:
        - stage (int).
        - indexer_types: the 78-entry full/shared list from the HF
          config, passed by the caller (LMCache does not hold the HF
          config itself).

        Output: int. When indexer_types is None, falls back to the
        model layer count (the GLM-5 all-full behavior)."""
        if indexer_types is None:
            return self.layers_of(stage)
        s, e = self.ranges[stage]
        return sum(1 for t in indexer_types[s:e] if t == "full")


_MANIFEST: PPStageManifest = None


def build_and_validate_manifest(num_total_layers: int,
                                pp_stage_count: int) -> PPStageManifest:
    """Build a manifest with vLLM's default even partition.

    Computes each stage's range with vllm get_pp_indices, then
    validates the ranges are contiguous, non-overlapping and cover
    [0, num_total_layers) exactly (assertion failure otherwise).

    Inputs: num_total_layers (int), pp_stage_count (int > 1).
    Output: the built PPStageManifest (not stored in the module
    global)."""
    ranges = {}
    for stage in range(pp_stage_count):
        ranges[stage] = get_pp_indices(num_total_layers, stage, pp_stage_count)
    # Validate: contiguous, non-overlapping, covering
    # [0, num_total_layers).
    covered = sorted(ranges.values())
    assert covered[0][0] == 0
    assert covered[-1][1] == num_total_layers
    for i in range(1, len(covered)):
        assert covered[i][0] == covered[i-1][1], f"gap/overlap in {covered}"
    return PPStageManifest(pp_stage_count, num_total_layers, ranges)


def init_manifest_from_env(num_total_layers: int,
                           indexer_types=None) -> PPStageManifest:
    """Build and store the process-wide manifest from the environment.

    PP_LAYER_PARTITION (e.g. "18,20,20,20") explicitly lists the
    per-stage layer counts and must exactly match the P side's
    VLLM_PP_LAYER_PARTITION. The D-side decoder itself runs PP=1 and
    cannot set VLLM_PP_LAYER_PARTITION directly (its get_pp_indices
    would fail on the stage-count mismatch), hence this separate
    variable. Without it, falls back to vLLM's default even split
    (get_pp_indices). PP_STAGE_COUNT <= 1 clears the manifest (None).

    Inputs:
    - num_total_layers (int): whole-model layer count.
    - indexer_types: the 78-entry full/shared list used for per-stage
      standalone indexer-cache counting (GLM-5.3: only full layers
      have a standalone cache).

    Output: the stored PPStageManifest (or None when PP_STAGE_COUNT
    <= 1). Raises ValueError when PP_LAYER_PARTITION disagrees with
    the stage count or layer total."""
    global _MANIFEST
    cnt = int(os.environ.get("PP_STAGE_COUNT", "1"))
    if cnt <= 1:
        _MANIFEST = None
        return _MANIFEST
    explicit = os.environ.get("PP_LAYER_PARTITION", "").strip()
    if explicit:
        counts = [int(x) for x in explicit.split(",")]
        if len(counts) != cnt:
            raise ValueError(
                f"PP_LAYER_PARTITION {explicit} has {len(counts)} stages, "
                f"expected {cnt}")
        if sum(counts) != num_total_layers:
            raise ValueError(
                f"PP_LAYER_PARTITION {explicit} sums to {sum(counts)}, "
                f"expected {num_total_layers}")
        ranges = {}
        start = 0
        for stage, n in enumerate(counts):
            ranges[stage] = (start, start + n)
            start += n
        _MANIFEST = PPStageManifest(cnt, num_total_layers, ranges)
    else:
        _MANIFEST = build_and_validate_manifest(num_total_layers, cnt)
    _MANIFEST._indexer_types = list(indexer_types) if indexer_types else None
    return _MANIFEST


def get_manifest() -> PPStageManifest:
    """Return the process-wide manifest (or None until initialized).

    Input: none. Output: the stored PPStageManifest set by
    init_manifest_from_env, or None."""
    return _MANIFEST
