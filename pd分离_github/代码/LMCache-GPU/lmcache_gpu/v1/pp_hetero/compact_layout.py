# SPDX-License-Identifier: Apache-2.0
"""D-side compact (dim-concat) wire layout registry.

The P side (LMCache-TPU) stores [1, 1, T, row_bytes] uint8 objects:
each token row = KVCache rows (656B) and IndexerCache rows (132B)
concatenated along dim(-1) in layer order, the indexer rows carrying
their fp32 scale. This module owns the D-side registry of that layout:
layer widths and layer-name roles recorded at register_kv_caches time
(in registration order), the derived sizes (unified row width,
indexer k/scale split), and the get-boundary helpers that stamp valid
byte counts on retrieved objects.

All sizes derive from registered tensor shapes plus stashed HF config
values; a missing derivation precondition fails fast instead of
guessing a layout.
"""

import torch

from lmcache.logging import init_logger
from lmcache_gpu.v1.pp_hetero.manifest import get_manifest

logger = init_logger(__name__)


class CompactLayout:
    """Registry of the D-side compact wire layout.

    State (written once at register_kv_caches time, in registration
    order; lists mutate in place so holders of references stay valid):
    - widths: list[int], per-layer row width (656 model / 132 indexer
      for GLM-5.3; 99 entries in vLLM registration order).
    - roles: list[str], "model" | "indexer" per layer, derived from
      layer names (indexer-named entries are indexer caches).
    - block_size: int, tokens per page, taken from a model layer.
    - mooncake_instances: connectors to resize before their first get.

    Query methods read this state and raise RuntimeError when a
    precondition is missing (fail-fast). Object helpers operate on
    retrieved memory objects.
    """

    def __init__(self):
        self.widths: list = []
        self.roles: list = []
        self.block_size: int = 0
        self.mooncake_instances: list = []
        self._diag_left = 30

    # ------------------------------------------------------------- state
    def reset(self):
        """Clear all registered state (tests only).

        Input: none. Output: None; widths/roles emptied, block_size
        zeroed, mooncake_instances cleared."""
        self.widths[:] = []
        self.roles[:] = []
        self.block_size = 0
        self.mooncake_instances[:] = []

    def update_from_kv_caches(self, items):
        """Record layer widths/roles/block size from registered caches.

        Inputs: items = list[(layer_name, paged_tensor)] in vLLM
        registration order. Output: None; overwrites widths, roles
        and block_size (model-layer page size) in place."""
        self.widths[:] = [int(v.shape[-1]) for _, v in items]
        self.roles[:] = [
            "indexer" if "indexer" in str(k) else "model"
            for k, _ in items
        ]
        self.block_size = int(next(
            v.shape[1] for (k, v), r in zip(items, self.roles)
            if r == "model"))

    # ----------------------------------------------------------- queries
    def get_roles(self):
        """Copy of the layer-name role list, or None when unregistered.

        Input: none. Output: list[str] ("model"|"indexer" per layer,
        registration order) or None."""
        return list(self.roles) if self.roles else None

    def require_roles(self):
        """The role list, raising when missing or misaligned.

        A missing/misaligned role table is an initialization-order
        bug (register_kv_caches must run first), so fail fast.

        Input: none. Output: list[str] aligned with self.widths."""
        roles = self.get_roles()
        if roles is None or len(roles) != len(self.widths):
            raise RuntimeError(
                f"layer roles missing/misaligned (roles={len(roles or [])} "
                f"widths={len(self.widths)}): register_kv_caches must "
                "run before any compact path")
        return roles

    def row_bytes(self):
        """Unified wire row width = max stage content width.

        GLM-5 (equal pairs): (model_w+idx_w) * max stage layers.
        GLM-5.3 (unequal): max over stages of n_model*model_w +
        n_idx*idx_w (indexer layers counted at their full-layer
        positions via manifest.indexer_layers_of). Single stage: the
        whole-model row width. Returns 0 when nothing is registered
        or a role group is empty.

        Input: none. Output: int (GLM-5.3 = 13,780; GLM-5 = 15,760)."""
        if not self.widths:
            return 0
        roles = self.require_roles()
        model_ws = [w for w, r in zip(self.widths, roles) if r == "model"]
        idx_ws = [w for w, r in zip(self.widths, roles) if r == "indexer"]
        if not model_ws or not idx_ws:
            return 0
        model_w = max(model_ws)
        idx_w = max(idx_ws)
        m = get_manifest()
        if m is None or m.pp_stage_count <= 1:
            n_model = sum(1 for r in roles if r == "model")
            n_idx = len(self.widths) - n_model
            return n_model * model_w + n_idx * idx_w
        idx_types = self.indexer_types()
        best = 0
        for s in range(m.pp_stage_count):
            ls, le = m.ranges[s]
            n_model = le - ls
            n_idx = m.indexer_layers_of(s, indexer_types=idx_types)
            best = max(best, n_model * model_w + n_idx * idx_w)
        return best

    def indexer_types(self):
        """HF config indexer_types (full/shared list, 78 entries).

        Read from cache_engine._dsa_params (stashed by the connector
        constructor from vllm_config); used for per-stage indexer
        cache counting.

        Input: none. Output: the list or None when not stashed."""
        try:
            from lmcache_gpu.v1 import cache_engine
            return cache_engine._dsa_params.get("indexer_types")
        except Exception:
            return None

    def indexer_k_dim(self):
        """HF config index_head_dim (indexer k-plane fp8 bytes/token).

        Read from cache_engine._dsa_params; 0 when not stashed.

        Input: none. Output: int (GLM-5.3 = 128; 0 = unknown)."""
        try:
            from lmcache_gpu.v1 import cache_engine
            return int(cache_engine._dsa_params.get("indexer_head_dim") or 0)
        except Exception:
            return 0

    def indexer_scale_w(self):
        """Indexer in-row scale width = measured row width - k plane.

        vLLM builds the indexer row width as head_dim +
        head_dim // quant_block_size * 4, so the k plane is always
        index_head_dim wide (fp8, one byte per element) and the
        remainder is the scale plane; deriving it as a difference
        adapts automatically to scale packing changes. Fails fast
        when the derivation preconditions are missing.

        Input: none. Output: int (GLM-5.3 = 132-128 = 4)."""
        k_dim = self.indexer_k_dim()
        roles = self.get_roles()
        if k_dim <= 0 or not roles or not self.widths \
                or len(roles) != len(self.widths):
            raise RuntimeError(
                "indexer scale width not derivable: need register_kv_caches "
                f"(roles={len(roles or [])}, widths={len(self.widths)}) "
                f"and stashed index_head_dim (got {k_dim})")
        idx_ws = {w for w, r in zip(self.widths, roles) if r == "indexer"}
        if len(idx_ws) != 1:
            raise RuntimeError(f"indexer widths not uniform: {sorted(idx_ws)}")
        scale_w = idx_ws.pop() - k_dim
        if scale_w <= 0:
            raise RuntimeError(
                f"indexer scale width {scale_w} <= 0 "
                f"(w={scale_w + k_dim}, k={k_dim}); unexpected layout")
        return scale_w

    def stage_layer_counts(self):
        """Per-stage model layer counts from the manifest.

        Input: none. Output: list[int] or None (PP<=1 / no manifest)."""
        m = get_manifest()
        if m is None or m.pp_stage_count <= 1:
            return None
        return [m.layers_of(s) for s in range(m.pp_stage_count)]

    # --------------------------------------------------- object helpers
    @staticmethod
    def get_raw(obj):
        """Flat raw bytes of a retrieved object.

        Mooncake-allocated objects expose raw_tensor (.tensor is None
        for them); the CPU paged pool (MixedMemoryAllocator) can hand
        out a tuple of tensors (one per shape group) -- mooncake
        writes contiguously from data_ptr across groups, so flatten
        into one tensor to restore the real byte order.

        Input: obj (MemoryObj). Output: flat tensor or None."""
        t = getattr(obj, "raw_tensor", None)
        if t is None:
            t = getattr(obj, "tensor", None)
        if isinstance(t, (tuple, list)):
            t = torch.cat([x.reshape(-1) for x in t if x is not None])
        return t

    @staticmethod
    def total_bytes(obj):
        """Total raw buffer bytes (tuple groups summed, no cat).

        Input: obj (MemoryObj). Output: int (0 when no buffer)."""
        t = getattr(obj, "raw_tensor", None)
        if t is None:
            t = getattr(obj, "tensor", None)
        if t is None:
            return 0
        if isinstance(t, (tuple, list)):
            return sum(x.numel() for x in t if x is not None)
        return t.numel()

    def resize_mooncake_connector(self, conn):
        """Rewrite a connector's allocation sizes to compact sizes.

        The constructor only has config info and allocates by the MLA
        width snapshot; the compact object sizes derive from
        row_bytes(). The mooncake C layer requires the local buffer
        to equal the remote object size exactly, otherwise the get
        fails. Idempotent (skips when already resized or nothing is
        registered).

        Input: conn (MooncakestoreConnector). Output: None; mutates
        conn.meta_shapes / full_chunk_size_bytes / single_token_size."""
        if conn is None or getattr(conn, "_pd_resized", False):
            return
        if not self.widths:
            return
        row = self.row_bytes()
        old_full = int(getattr(conn, "full_chunk_size_bytes", 0) or 0)
        old_sts = int(getattr(conn, "single_token_size", 0) or 0)
        if old_full <= 0 or old_sts <= 0:
            return
        chunk_tokens = old_full // old_sts
        conn.meta_shapes = [torch.Size([1, 1, chunk_tokens, row])]
        conn.full_chunk_size_bytes = chunk_tokens * row
        conn.single_token_size = row
        conn._pd_resized = True
        logger.info(
            "[COMPACT-Cache] mooncake connector resized: sts %d -> %d "
            "(chunk=%d tokens)", old_sts, row, chunk_tokens,
        )

    def unpack_results(self, conn, results):
        """Get-boundary passthrough: return objects as-is, stamped.

        Unpacking/assembly lives downstream (assemble_pp_stages cat +
        dsa_aware_to_gpu H2D + scatter), so this only stamps
        _pd_compact_bytes -- the valid byte count -- on each result
        (mooncake receive buffers are allocated by the theoretical
        constructor-time size and can exceed bytes_read). The
        per-object count comes from the obj attribute stamped by the
        reshape passthrough (batch-safe: every object of a multi-key
        batch carries its own count); the connector-level
        _pd_last_compact_read only serves as the fallback for objects
        without the attr (single-key legacy path) and is read and
        cleared here.

        Inputs: conn (the connector whose get finished), results
        (list[MemoryObj|None]). Output: results unchanged (objects
        annotated with _pd_compact_bytes)."""
        br = int(getattr(conn, "_pd_last_compact_read", 0) or 0)
        row = self.row_bytes()
        if not (br > 0 and row > 0 and br % row == 0):
            br = 0
        for r in results:
            if r is None:
                continue
            obj_val = int(getattr(r, "_pd_compact_bytes", 0) or 0)
            if obj_val > 0:
                continue
            val = br if (br and self.total_bytes(r) >= br) else 0
            try:
                r._pd_compact_bytes = val
            except AttributeError:
                pass
        conn._pd_last_compact_read = 0
        if self._diag_left > 0:
            self._diag_left -= 1
            logger.info(
                "[COMPACT-Cache][PASS] bytes_read=%d row=%d results=%d",
                br, row, len(results),
            )
        return results


_COMPACT_LAYOUT: "CompactLayout | None" = None


def get_compact_layout() -> CompactLayout:
    """Return the process-wide CompactLayout singleton.

    Input: none. Output: the shared CompactLayout instance."""
    global _COMPACT_LAYOUT
    if _COMPACT_LAYOUT is None:
        _COMPACT_LAYOUT = CompactLayout()
    return _COMPACT_LAYOUT
