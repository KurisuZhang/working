# SPDX-License-Identifier: Apache-2.0
"""
Monkey patches for LMCacheEngine on NVIDIA GPU (Decode side).

Enables heterogeneous PD disaggregation where:
- Prefill side (e.g., TPU) stores full KV cache via lmserver
- Decode side (NVIDIA GPU) retrieves full KV and scatters to local TP ranks

Activated by extra_config: {"first_rank_in_charge": true}
"""

# Standard
from typing import List, Optional, Union
import math
import time
import asyncio
import os

# Third Party
import torch
import torch.distributed as dist

# First Party
from lmcache.logging import init_logger
from lmcache.utils import CacheEngineKey, _lmcache_nvtx_annotate
from lmcache.v1.cache_engine import LMCacheEngine, ProcessedChunk
from lmcache.v1.memory_management import (
    MemoryFormat,
    MemoryObjMetadata,
    TensorMemoryObj,
)
from lmcache.v1.config import LMCacheEngineConfig
import hashlib
from lmcache.v1.storage_backend.local_cpu_backend import LocalCPUBackend
from lmcache.v1.storage_backend.connector.lm_connector import LMCServerConnector
from lmcache.v1.protocol import ClientCommand, ClientMetaMessage
from lmcache.v1.storage_backend.remote_backend import RemoteBackend
from lmcache.v1.storage_backend.storage_manager import StorageManager
import lmcache.v1.storage_backend as storage_backend_module
from lmcache.v1.storage_backend.connector.base_connector import RemoteConnector
from lmcache.integration.vllm.utils import get_size_bytes
from lmcache_gpu.v1.pp_hetero.manifest import (
    init_manifest_from_env,
    get_manifest,
)
from lmcache_gpu.v1.pp_hetero import compact_layout
from lmcache_gpu.v1.pp_hetero.compact_assembler import (
    assemble_pp_stages,
    compact_row_total,
)
from vllm.distributed.utils import get_pp_indices

logger = init_logger(__name__)

# ---- LMCACHE_PD_VERIFY raw data dump control ----
# Fingerprints (sum/md5/leading+trailing bytes) always print and are
# negligible in size; raw chunk data is large (MBs to tens of MBs per
# chunk), so dumping is opt-in and capped by a total byte budget.
_PD_VERIFY_RAW_STATE = {"bytes": 0, "stopped": False}


def _pd_verify_dump_raw_enabled() -> bool:
    """Whether to dump raw chunk data (default off, fingerprints only)."""
    return os.environ.get("LMCACHE_PD_VERIFY_DUMP_RAW", "0") == "1"


def _pd_verify_max_bytes() -> int:
    """Total raw-dump budget in MB; dumping stops past it (fingerprints
    keep printing)."""
    try:
        return max(0, int(os.environ.get("LMCACHE_PD_VERIFY_MAX_MB", "2048"))) * 1024 * 1024
    except Exception:
        return 2048 * 1024 * 1024

# Module-level DSA parameters, populated by _set_dsa_params_from_vllm_config()
# during connector creation (when vllm_config is available), used by
# nvidia_hetero_init_chunk_meta (which cannot access vllm_config).
_dsa_params = {
    "qk_rope_head_dim": None,
    "quant_block_size": None,
    "num_indexer_layers": None,
    "kv_lora_rank": None,
    "indexer_types": None,
    "indexer_head_dim": None,
}


def _set_dsa_params_from_vllm_config(vllm_config):
    """Extract DSA parameters from vllm_config.hf_config and store them
    in the module-level _dsa_params dict.

    Called from LMCacheGpuConnectorV1Dynamic.__init__ which has
    access to vllm_config. This allows nvidia_hetero_init_chunk_meta to
    read DSA parameters without needing them in LMCache config extra_config.
    """
    global _dsa_params
    try:
        hf_config = vllm_config.model_config.hf_text_config
        kv_lora_rank = getattr(hf_config, "kv_lora_rank", None)
        qk_rope_head_dim = getattr(hf_config, "qk_rope_head_dim", None)
        if kv_lora_rank is not None and qk_rope_head_dim is not None:
            quant_config = vllm_config.quant_config
            weight_block_size = getattr(quant_config, "weight_block_size", None)
            quant_block_size = (weight_block_size[0] if weight_block_size else 128)

            indexer_types = getattr(hf_config, "indexer_types", None)
            if indexer_types is not None:
                num_indexer_layers = sum(1 for t in indexer_types if t == "full")
            else:
                num_indexer_layers = getattr(hf_config, "num_hidden_layers", 0)

            _dsa_params.update({
                "qk_rope_head_dim": qk_rope_head_dim,
                "quant_block_size": quant_block_size,
                "num_indexer_layers": num_indexer_layers,
                "kv_lora_rank": kv_lora_rank,
                "indexer_types": list(indexer_types) if indexer_types else None,
                "indexer_head_dim": getattr(hf_config, "index_head_dim", None),
            })
            logger.info(
                "DSA params from vllm_config: kv_lora_rank=%s, qk_rope_head_dim=%s, "
                "quant_block_size=%s, num_indexer_layers=%s, indexer_head_dim=%s",
                kv_lora_rank, qk_rope_head_dim,
                quant_block_size, num_indexer_layers,
                _dsa_params["indexer_head_dim"],
            )
    except Exception as e:
        logger.debug("Failed to extract DSA params from vllm_config: %s", e)


def get_mla_packed_layout():
    """Compute the fp8_ds_mla packed layout sizes from the DSA params.

    Returns (mla_hidden, indexer_hidden, fp8_size, scales_size, kpe_size):
      mla_hidden    = kv_lora_rank + 2*qk_rope_head_dim + 4*scale_w  (e.g. 656)
      indexer_hidden = indexer_head_dim + 4                            (e.g. 132)
    Values derive from the model config captured in dsa_params; the
    literal 4 is the fp32 scale itemsize (mirrors vllm's indexer cache
    construction formula head_dim + head_dim // quant_block_size * 4).
    Note: the runtime scatter/gather paths do NOT rely on this function's
    +4 - they derive the scale width from the measured layer width minus
    index_head_dim (see compact_layout.CompactLayout.indexer_scale_w).
    """
    kv_lora_rank = _dsa_params["kv_lora_rank"] or 512
    qk_rope_head_dim = _dsa_params["qk_rope_head_dim"] or 64
    quant_block_size = _dsa_params["quant_block_size"] or 128
    indexer_head_dim = _dsa_params.get("indexer_head_dim") or 128

    scale_w = kv_lora_rank // quant_block_size
    fp8_size = kv_lora_rank
    scales_size = 4 * scale_w
    kpe_size = 2 * qk_rope_head_dim
    mla_hidden = fp8_size + scales_size + kpe_size
    indexer_hidden = indexer_head_dim + 4
    return mla_hidden, indexer_hidden, fp8_size, scales_size, kpe_size


def _short_key_for_log(key: CacheEngineKey) -> str:
    """Render a cache key compactly for logs (truncated at 160 chars).

    Input: key (CacheEngineKey). Output: the key's string form."""
    if hasattr(key, "to_string"):
        text = key.to_string()
    else:
        text = str(key)
    return text if len(text) <= 160 else text[:157] + "..."


def _install_retrieve_backend_trace() -> None:
    """Patch StorageManager.batched_get to log the retrieve backend.

    Installs traced_batched_get once (guarded by a class flag).
    Input: none. Output: None (StorageManager.batched_get replaced)."""
    if getattr(StorageManager, "_hetero_retrieve_backend_trace_patched", False):
        return

    def traced_batched_get(self, keys, location=None):
        """batched_get wrapper logging per-backend hit counts and cost.

        Inputs: self (StorageManager), keys (list[CacheEngineKey]),
        location (backend filter). Output: the hit objects list or
        None; logs one line per probed backend plus a MISS line."""
        for backend_name, storage_backend in self.storage_backends.items():
            if location and backend_name != location:
                continue
            t_backend = time.perf_counter()
            memory_objs = storage_backend.batched_get_blocking(keys)
            if memory_objs:
                hit_chunks = sum(1 for obj in memory_objs if obj is not None)
                logger.info(
                    "[RetrieveBackend] backend=%s requested_chunks=%d "
                    "hit_chunks=%d location=%s cost=%.3f ms keys=%s",
                    backend_name,
                    len(keys),
                    hit_chunks,
                    location or "auto",
                    (time.perf_counter() - t_backend) * 1000,
                    [_short_key_for_log(key) for key in keys[:3]],
                )
                return memory_objs
        logger.info(
            "[RetrieveBackend] backend=MISS requested_chunks=%d location=%s keys=%s",
            len(keys),
            location or "auto",
            [_short_key_for_log(key) for key in keys[:3]],
        )
        return None

    StorageManager.batched_get = traced_batched_get
    StorageManager._hetero_retrieve_backend_trace_patched = True
    logger.info("Monkey patched StorageManager.batched_get to log retrieve backend.")


_install_retrieve_backend_trace()


# ==========================================
# Monkey patching LMCacheEngineConfig to fix Lookup hit mismatches
# ==========================================
_original_get_lookup_worker_ids = LMCacheEngineConfig.get_lookup_server_worker_ids

def nvidia_get_lookup_server_worker_ids(self, use_mla, world_size):
    """Return [0] as the lookup server when first_rank_in_charge is on.

    Inputs: self (LMCacheEngineConfig), use_mla, world_size (both
    forwarded upstream). Output: list of worker ids."""
    first_rank_in_charge = self.get_extra_config_value("first_rank_in_charge", False)
    if first_rank_in_charge:
        return [0]
    return _original_get_lookup_worker_ids(self, use_mla, world_size)

LMCacheEngineConfig.get_lookup_server_worker_ids = nvidia_get_lookup_server_worker_ids


# ==========================================
# Monkey patching LocalCPUBackend to avoid 100GB Host memory waste per node
# ==========================================
_original_init_allocator = LocalCPUBackend.initialize_allocator

def nvidia_init_allocator(self, config, metadata=None):
    """Suppress local CPU allocation on non-first ranks.

    With first_rank_in_charge, non-first ranks set
    max_local_cpu_size to 0 before delegating, avoiding per-node
    host memory waste.

    Inputs: self (LocalCPUBackend), config (LMCacheEngineConfig),
    metadata (LMCacheMetadata or None). Output: the upstream
    initialize_allocator return value."""
    first_rank_in_charge = config.get_extra_config_value("first_rank_in_charge", False)
    if first_rank_in_charge and metadata is not None and not metadata.is_first_rank():
        # Force CPU memory allocation to 0 for non-first ranks to avoid massive memory leaks
        config.max_local_cpu_size = 0.0
        logger.debug(f"[info] Hetero PD (NVIDIA): Suppressed local CPU allocations for non-first rank (worker_id={metadata.worker_id}).")
    return _original_init_allocator(self, config, metadata)

LocalCPUBackend.initialize_allocator = nvidia_init_allocator


# ==========================================
# Monkey patching CreateStorageBackends
# ==========================================

_original_create_storage_backends = storage_backend_module.CreateStorageBackends

def nvidia_create_storage_backends(config, metadata, *args, **kwargs):
    """Skip RemoteBackend/MooncakeStore init on non-first ranks.

    With first_rank_in_charge and a remote_url configured, non-first
    ranks temporarily clear config.remote_url (restored in finally)
    so the upstream factory builds local backends only.

    Inputs: config (LMCacheEngineConfig), metadata
    (LMCacheMetadata), forwarded args/kwargs. Output: the upstream
    backends result."""
    first_rank_in_charge = config.get_extra_config_value(
        "first_rank_in_charge", False
    )
    if (
        first_rank_in_charge
        and metadata is not None
        and not metadata.is_first_rank()
        and config.remote_url is not None
    ):
        remote_url = config.remote_url
        config.remote_url = None
        logger.info(
            "Heterogeneous PD: skip RemoteBackend/MooncakeStore initialization "
            "for non-first rank worker_id=%s because first_rank_in_charge is enabled.",
            metadata.worker_id,
        )
        try:
            return _original_create_storage_backends(
                config, metadata, *args, **kwargs
            )
        finally:
            config.remote_url = remote_url

    return _original_create_storage_backends(config, metadata, *args, **kwargs)

storage_backend_module.CreateStorageBackends = nvidia_create_storage_backends

# ==========================================
# Monkey patching LMCacheEngine.__init__
# ==========================================

_original_init = LMCacheEngine.__init__

def nvidia_hetero_init(self, *args, **kwargs):
    """LMCacheEngine.__init__ replacement enabling heterogeneous PD.

    Initializes the PP manifest BEFORE the upstream __init__ (the
    StorageManager -> RemoteBackend -> RemoteConnector chain reads
    it to size per-stage chunks), then enables first_rank_in_charge
    mode (save_only_first_rank, hetero_pd, broadcast stream) or
    clears it.

    Inputs: self (LMCacheEngine), forwarded init args/kwargs (the
    metadata arg carries kv_shape). Output: None (upstream __init__
    side effects)."""
    # ---- PP hetero: the manifest must exist before _original_init ----
    # _original_init builds StorageManager -> RemoteBackend ->
    # RemoteConnector, whose init reads the manifest for per-stage
    # layer counts.
    _md = args[1] if len(args) > 1 else kwargs.get("metadata")
    if _md is not None and _md.kv_shape is not None:
        # kv_shape[0] is the whole-model layer count (the D side runs
        # all layers at PP=1); the manifest splits it by
        # PP_STAGE_COUNT into per-stage counts for init_chunk_meta
        # and assemble_pp_stages. indexer_types (full/shared) counts
        # the per-stage standalone indexer caches (only full layers
        # have one on GLM-5.3).
        init_manifest_from_env(_md.kv_shape[0],
                               indexer_types=_dsa_params.get("indexer_types"))

    _original_init(self, *args, **kwargs)

    first_rank_in_charge = self.config.get_extra_config_value(
        "first_rank_in_charge", False
    )

    if first_rank_in_charge:
        self.save_only_first_rank = True
        self.hetero_pd = True

        # Sync token_database so CacheEngineKey uses world_size=1
        if hasattr(self, "token_database") and self.token_database is not None:
            self.token_database.save_only_first_rank = True

        # Ensure broadcast_stream exists for non-MLA path
        if self.gpu_connector is not None and not hasattr(self, "broadcast_stream"):
            if hasattr(self.gpu_connector, "load_stream"):
                self.broadcast_stream = self.gpu_connector.load_stream
            else:
                self.broadcast_stream = torch.cuda.Stream()

        logger.debug(
            "Heterogeneous PD enabled (first_rank_in_charge). "
            "rank=%d, world_size=%d, use_mla=%s",
            self.metadata.worker_id,
            self.metadata.world_size,
            self.metadata.use_mla,
        )
        _manifest = get_manifest()
        if _manifest is not None:
            logger.info(
                "[PP-hetero] D-side manifest: pp_stage_count=%d "
                "num_total_layers=%d ranges=%s",
                _manifest.pp_stage_count,
                _manifest.num_total_layers,
                _manifest.ranges,
            )
    else:
        self.hetero_pd = False


LMCacheEngine.__init__ = nvidia_hetero_init


# ==========================================
# Scatter implementation for non-MLA retrieve
# ==========================================
def _scatter_memory_objs(
    self,
    reordered_chunks: List[ProcessedChunk],
    ret_mask: torch.Tensor,
):
    """
    Scatter full KV tensors from first_rank to all ranks.

    For each chunk retrieved by first_rank:
    1. Split the full KV tensor [2, L, T, D_total] along dim=-1
       into tp_size shards of [2, L, T, d_per_rank]
    2. Broadcast each shard (iteratively) - all ranks receive,
       but only the target rank keeps its shard.

    This replaces the standard broadcast (where all ranks get
    identical data) for the non-MLA heterogeneous PD case.
    """
    tp_size = self.metadata.world_size
    d_per_rank = self.gpu_connector.hidden_dim_size
    current_device = (
        torch.cuda.current_device() if torch.cuda.is_available() else "cpu"
    )

    if self.metadata.is_first_rank():
        chunk_count = len(reordered_chunks)
        self.broadcast_object_fn(chunk_count, self.metadata.first_rank)

        for key, memory_obj, start, end in reordered_chunks:
            # Broadcast metadata (same for all ranks)
            metadata_dict = memory_obj.metadata.to_dict()
            combined = (start, end, metadata_dict)
            self.broadcast_object_fn(combined, self.metadata.first_rank)

            # full KV: [2, L, T, D_total]
            if memory_obj.tensor is None:
                logger.error(f"CRITICAL: memory_obj.tensor is None! type(memory_obj)={type(memory_obj)}, ref_count={getattr(memory_obj.meta, 'ref_count', 'unknown')}, pin_count={getattr(memory_obj.meta, 'pin_count', 'unknown')}, valid={getattr(memory_obj, 'valid', 'unknown')}")
            full_kv = memory_obj.tensor.to(current_device)
            _dk_tensor = memory_obj.tensor
            logger.debug(
                "[DIAG-SCATTER-D] Rank0 scatter: key=%s start=%d end=%d "
                "original_tensor: shape=%s dtype=%s device=%s data_ptr=0x%x "
                "full_kv_on_gpu: shape=%s dtype=%s device=%s "
                "nbytes=%d shard_shape=%s tp_size=%d",
                key.to_string() if key else "None", start, end,
                _dk_tensor.shape, _dk_tensor.dtype, _dk_tensor.device,
                _dk_tensor.data_ptr(),
                full_kv.shape, full_kv.dtype, full_kv.device,
                full_kv.numel() * full_kv.element_size(),
                torch.Size(list(full_kv.shape[:-1]) + [full_kv.shape[-1] // tp_size]), tp_size,
            )
            shards = list(full_kv.chunk(tp_size, dim=-1))
            shards = [s.contiguous() for s in shards]

            my_shard = torch.empty_like(shards[0])
            
            t_scatter = time.perf_counter()
            dist.scatter(my_shard, scatter_list=shards, src=0)
            cost_ms = (time.perf_counter() - t_scatter) * 1000
            sz_bytes = my_shard.numel() * my_shard.element_size()
            logger.debug(f"[info] Hetero Scatter (Rank 0): shape={my_shard.shape}, size={sz_bytes} bytes ({sz_bytes/1024**2:.2f} MB), cost={cost_ms:.2f} ms")

            # Replace first_rank's own memory_obj with its shard (rank 0)
            my_shard = shards[0].contiguous()
            shard_shape = my_shard.shape
            shard_meta = MemoryObjMetadata(
                shape=shard_shape,
                dtype=memory_obj.metadata.dtype,
                address=0,
                phy_size=0,
                ref_count=1,
                fmt=memory_obj.metadata.fmt,
            )
            shard_obj = TensorMemoryObj(
                raw_data=my_shard,
                metadata=shard_meta,
                parent_allocator=None,
            )
            # The retrieved object is the full-KV PDBackend mailbox object.
            # Upstream retrieve() will later iterate over reordered_chunks and
            # release whatever object remains in the tuple. Since we replace
            # the full object with a temporary rank-local shard, the full object
            # must be detached from PDBackend.data and released here, exactly
            # once, using the same remove-then-refdown order as the normal
            # retrieve tail. Store key=None in reordered_chunks so the upstream
            # tail only releases the temporary shard and does not run a second
            # PDBackend remove for the original mailbox key.
            idx = reordered_chunks.index((key, memory_obj, start, end))
            reordered_chunks[idx] = (None, shard_obj, start, end)
            if self.remove_after_retrieve and self.storage_manager is not None:
                self.storage_manager.remove(key)
            memory_obj.ref_count_down()

    else:
        chunk_count = self.broadcast_object_fn(None, self.metadata.first_rank)
        if chunk_count is None:
            logger.warning(
                "rank=%d received None chunk_count in scatter",
                self.metadata.worker_id,
            )
            return

        for _ in range(chunk_count):
            combined = self.broadcast_object_fn(None, self.metadata.first_rank)
            if combined is None:
                logger.warning(
                    "rank=%d received None metadata in scatter",
                    self.metadata.worker_id,
                )
                break
            start, end, metadata_dict = combined
            ret_mask[start:end] = True

            # Parse metadata to get shape info for shard allocation
            full_meta = MemoryObjMetadata.from_dict(metadata_dict)
            # Compute shard shape: replace last dim with d_per_rank
            full_shape = list(full_meta.shape)
            shard_shape = torch.Size(full_shape[:-1] + [d_per_rank])

            my_shard = torch.empty(
                shard_shape,
                dtype=full_meta.dtype,
                device=current_device,
            )
            
            t_scatter = time.perf_counter()
            dist.scatter(my_shard, scatter_list=None, src=0)
            cost_ms = (time.perf_counter() - t_scatter) * 1000
            sz_bytes = my_shard.numel() * my_shard.element_size()
            logger.debug(f"[info] Hetero Scatter (Rank {self.metadata.worker_id}): shape={my_shard.shape}, size={sz_bytes} bytes ({sz_bytes/1024**2:.2f} MB), cost={cost_ms:.2f} ms")

            assert my_shard is not None

            shard_meta = MemoryObjMetadata(
                shape=shard_shape,
                dtype=full_meta.dtype,
                address=0,
                phy_size=0,
                ref_count=1,
                fmt=full_meta.fmt,
            )
            memory_obj = TensorMemoryObj(
                raw_data=my_shard,
                metadata=shard_meta,
                parent_allocator=None,
            )
            reordered_chunks.append((None, memory_obj, start, end))
            logger.debug(
                "[DIAG-SCATTER-D] Rank%d received shard: shape=%s dtype=%s device=%s "
                "start=%d end=%d nbytes=%d",
                self.metadata.worker_id,
                my_shard.shape, my_shard.dtype, my_shard.device,
                start, end,
                my_shard.numel() * my_shard.element_size(),
            )


# ==========================================
# Monkey patching _broadcast_or_receive_memory_objs
# ==========================================
_original_broadcast_or_receive = LMCacheEngine._broadcast_or_receive_memory_objs


def nvidia_broadcast_or_receive_memory_objs(
    self,
    reordered_chunks: List[ProcessedChunk],
    ret_mask: torch.Tensor,
):
    """
    Dispatch between broadcast (MLA) and scatter (non-MLA) based on
    hetero_pd flag and use_mla.
    """
    if not getattr(self, "hetero_pd", False) or self.metadata.use_mla:
        _original_broadcast_or_receive(self, reordered_chunks, ret_mask)
        # The layer-position mapping follows the objects across the
        # broadcast: the leader's GPU-resident assembled KV (used as
        # the broadcast send buffer) inherits it via the shared meta;
        # the other workers' rebuilt objects need one extra object
        # broadcast to re-attach it (to_dict drops custom
        # attributes).
        if self.metadata.is_first_rank():
            slots_list = [
                getattr(obj, "_pd_compact_slots", None)
                for _, obj, _, _ in reordered_chunks
            ]
            self.broadcast_object_fn(slots_list, self.metadata.first_rank)
        else:
            slots_list = self.broadcast_object_fn(None, self.metadata.first_rank)
            if slots_list:
                for entry, slots in zip(reordered_chunks, slots_list):
                    if slots is not None:
                        entry[1]._pd_compact_slots = slots
        # The broadcast (NCCL + the leader's H2D staging copy) was
        # enqueued on broadcast_stream; the downstream to_gpu scatter
        # runs on vLLM's default compute stream. The upstream retrieve
        # only synchronizes when the gpu_connector has no load_stream
        # (assuming to_gpu would stay on the same stream), which does
        # not hold here: without a wait, the scatter kernels can read
        # the broadcast buffers before the transfers complete and
        # write stale KV - the corrupted cache then derails every
        # later token of the request (echo / empty / repetition
        # outputs), nondeterministically per run. Synchronize here (we
        # are still inside the broadcast_stream context) so the
        # buffers are complete before any consumer stream reads them.
        self.broadcast_stream.synchronize()
        return
    # non-MLA hetero PD: scatter full KV to per-rank shards
    _scatter_memory_objs(self, reordered_chunks, ret_mask)


LMCacheEngine._broadcast_or_receive_memory_objs = (
    nvidia_broadcast_or_receive_memory_objs
)


# ==========================================
# Gather implementation for non-MLA store
# ==========================================
_original_store = LMCacheEngine.store


@_lmcache_nvtx_annotate
@torch.inference_mode()
def nvidia_hetero_store(
    self,
    tokens=None,
    hashes=None,
    offsets=None,
    mask=None,
    **kwargs,
):
    """
    Store with gather for non-MLA heterogeneous PD.

    All ranks extract KV from GPU, then gather shards to first_rank.
    First_rank concatenates into full KV and stores to backend.
    Non-first ranks return after gather.

    For MLA or non-hetero mode, delegates to original store.
    """
    if not getattr(self, "hetero_pd", False) or self.metadata.use_mla:
        # MLA or non-hetero: use original store (respects _is_passive)
        _original_store(self, tokens, hashes, offsets, mask, **kwargs)
        return

    # --- non-MLA hetero PD: all ranks participate ---
    assert self.gpu_connector is not None

    if mask is not None:
        num_to_store_tokens = torch.sum(mask).item()
    elif tokens is not None:
        num_to_store_tokens = len(tokens)
    elif hashes is not None:
        assert offsets is not None
        num_to_store_tokens = sum(offsets)
    else:
        raise ValueError("Either 'tokens' or 'hashes' must be provided.")

    monitor_req_id = self.stats_monitor.on_store_request(num_to_store_tokens)

    starts = []
    ends = []
    keys = []
    memory_objs = []
    tot_token_num = 0
    t = time.perf_counter()

    request_configs = kwargs.get("request_configs")
    if request_configs is not None and len(request_configs) != 0:
        assert isinstance(request_configs, dict)

    kv_dtype = self.metadata.kv_dtype

    for start, end, key in self.token_database.process_tokens(
        tokens, hashes, offsets, mask, request_configs=request_configs,
    ):
        assert isinstance(key, CacheEngineKey)
        num_tokens = end - start
        kv_shape = self.gpu_connector.get_shape(num_tokens)

        # Create standalone tensor (not from allocator) for all ranks
        # Must use pin_memory=True, otherwise lmc_ops DMA transfers will fail
        raw_tensor = torch.empty(
            math.prod(kv_shape) * kv_dtype.itemsize,
            dtype=torch.uint8,
            pin_memory=True,
        )
        meta = MemoryObjMetadata(
            shape=kv_shape,
            dtype=kv_dtype,
            address=0,
            phy_size=raw_tensor.numel(),
            ref_count=1,
            fmt=self.fmt if self.fmt else MemoryFormat.KV_2LTD,
        )
        memory_obj = TensorMemoryObj(
            raw_data=raw_tensor, metadata=meta, parent_allocator=None,
        )

        starts.append(start)
        ends.append(end)
        keys.append(key)
        memory_objs.append(memory_obj)
        tot_token_num += num_tokens

    if not memory_objs:
        self.stats_monitor.on_store_finished(monitor_req_id, 0)
        return

    # All ranks: extract KV shard from GPU
    self.gpu_connector.batched_from_gpu(memory_objs, starts, ends, **kwargs)

    # Gather shards to first_rank
    tp_size = self.metadata.world_size
    current_device = (
        torch.cuda.current_device() if torch.cuda.is_available() else "cpu"
    )

    gathered_objs = []
    for memory_obj in memory_objs:
        shard = memory_obj.tensor.to(current_device).contiguous()

        if self.metadata.is_first_rank():
            gather_list = [torch.empty_like(shard) for _ in range(tp_size)]
        else:
            gather_list = None
            
        t_gather = time.perf_counter()
        dist.gather(shard, gather_list=gather_list, dst=0)
        cost_ms = (time.perf_counter() - t_gather) * 1000
        sz_bytes = shard.numel() * shard.element_size()
        logger.debug(f"[info] Hetero Gather (Rank {self.metadata.worker_id}): shard_shape={shard.shape}, size={sz_bytes} bytes ({sz_bytes/1024**2:.2f} MB) sent, cost={cost_ms:.2f} ms")

        if self.metadata.is_first_rank():
            all_shards = [g.cpu() for g in gather_list]
            full_kv = torch.cat(all_shards, dim=-1)  # [2, L, T, D_total]
            full_shape = full_kv.shape
            raw_data = full_kv.contiguous().view(torch.uint8)
            full_meta = MemoryObjMetadata(
                shape=full_shape,
                dtype=kv_dtype,
                address=0,
                phy_size=raw_data.numel(),
                ref_count=1,
                fmt=memory_obj.metadata.fmt,
            )
            full_obj = TensorMemoryObj(
                raw_data=raw_data, metadata=full_meta, parent_allocator=None,
            )
            gathered_objs.append(full_obj)

    # Non-first ranks: done after gather
    if not self.metadata.is_first_rank():
        self.stats_monitor.on_store_finished(monitor_req_id, 0)
        return

    # First_rank: store full KV to backend
    assert self.storage_manager is not None
    t_put = time.perf_counter()
    transfer_spec = kwargs.get("transfer_spec", None)
    self.storage_manager.batched_put(keys, gathered_objs, transfer_spec=transfer_spec)
    put_time = time.perf_counter() - t_put

    tot_time = time.perf_counter() - t
    tot_kv_size = sum(obj.get_size() for obj in gathered_objs)

    logger.debug(
        "Hetero store: %d tokens, size: %.4f gb, cost %.4f ms, "
        "put_time: %.4f ms",
        tot_token_num,
        tot_kv_size / 1024**3,
        tot_time * 1000,
        put_time * 1000,
    )
    self.stats_monitor.on_store_finished(monitor_req_id, tot_token_num)


LMCacheEngine.store = nvidia_hetero_store

async def nvidia_blocking_send_put(self, key, memory_obj):
    """Send one KV object to the LMC server over the socket.

    Inputs: self (LMCServerConnector), key (CacheEngineKey),
    memory_obj (the object to send). Output: None (meta message +
    raw bytes sent)."""
    kv_bytes = memory_obj.byte_array
    kv_shape = memory_obj.get_shape()
    kv_dtype = memory_obj.get_dtype()
    memory_format = memory_obj.get_memory_format()

    async with self.async_socket_lock:
        self.client_socket.sendall(
            ClientMetaMessage(
                ClientCommand.PUT, key, len(kv_bytes),
                memory_format, kv_dtype, kv_shape,
            ).serialize()
        )
        self.client_socket.sendall(kv_bytes)

LMCServerConnector.put = nvidia_blocking_send_put


# _original_nvidia_submit_put_task = RemoteBackend.submit_put_task

# def nvidia_sync_submit_put_task(self, key, memory_obj):
#     future = _original_nvidia_submit_put_task(self, key, memory_obj)
#     if self.config.get_extra_config_value("first_rank_in_charge", False):
#         try:
#             future.result()
#         except Exception as e:
#             logger.warning(f"Sync put failed for key {key}: {e}")
#     return future

# RemoteBackend.submit_put_task = nvidia_sync_submit_put_task

# -------------------------------------------------------------------------
# Patch: Sync wait for MooncakeStore writes when enable_pd=False
# In pure MooncakeStore mode (no PDBackend), RemoteBackend writes are
# async fire-and-forget. With --sync-backend, proxy skips ZMQ wait, so
# we must ensure the MooncakeStore write completes before returning.
# When enable_pd=True, PDBackend P2P provides the sync guarantee.
# NOTE: The old sync_submit_put_task patch was ineffective because
# MooncakeStore uses the batched path (batched_submit_put_task), not
# the single-key path (submit_put_task).
# -------------------------------------------------------------------------
_original_nvidia_batched_submit = RemoteBackend.batched_submit_put_task

def _nvidia_sync_batched_submit_put_task(self, keys, memory_objs, transfer_spec=None,
                                         on_complete_callback=None):
    """Make MooncakeStore writes synchronous when enable_pd=False.

    Serializes each object, submits the batched put to the
    connection loop and blocks on the future (bounded by
    blocking_timeout_secs); with enable_pd the PDBackend P2P path
    already provides the sync guarantee, so it delegates upstream.

    Inputs: self (RemoteBackend), keys, memory_objs, transfer_spec,
    on_complete_callback. Output: the upstream return value (or
    None after the sync wait in the batched path)."""
    if self.config.enable_pd:
        return _original_nvidia_batched_submit(
            self, keys, memory_objs, transfer_spec, on_complete_callback
        )
    if self.connection is None or not self.connection.support_batched_put():
        return _original_nvidia_batched_submit(
            self, keys, memory_objs, transfer_spec, on_complete_callback
        )
    if self._mla_worker_id_as0_mode:
        return
    compressed_memory_objs = []
    for memory_obj in memory_objs:
        memory_obj.ref_count_up()
        compressed_memory_objs.append(self.serializer.serialize(memory_obj))
        memory_obj.ref_count_down()
    future = asyncio.run_coroutine_threadsafe(
        self.connection.batched_put(keys, compressed_memory_objs),
        self.loop,
    )
    timeout = getattr(self.config, 'blocking_timeout_secs', 10.0)
    try:
        future.result(timeout=timeout)
    except Exception as e:
        logger.warning(f"Sync batched put to MooncakeStore failed: {e}")
    with self.lock:
        self.put_tasks.difference_update(keys)

RemoteBackend.batched_submit_put_task = _nvidia_sync_batched_submit_put_task
logger.info("Patched RemoteBackend.batched_submit_put_task: "
            "sync wait when enable_pd=False (pure MooncakeStore mode)")


# -------------------------------------------------------------------------
# Patch: Rebase external memory to LocalCPUBackend pinned memory
# When enable_pd=False, external TensorMemoryObj (parent_allocator=None)
# from GPU gather is not registered with MooncakeStore RDMA. This patch
# intercepts batched_put and copies external memory to LocalCPUBackend's
# pinned memory before passing to the original batched_put.
# -------------------------------------------------------------------------

_original_nvidia_batched_put = StorageManager.batched_put

def _nvidia_rebased_batched_put(self, keys, memory_objs, transfer_spec=None, location=None):
    """Copy external (unregistered) objects into pinned CPU memory.

    With enable_pd=False, external TensorMemoryObj
    (parent_allocator None) from the GPU gather is not registered
    with MooncakeStore RDMA; this intercepts batched_put and
    rebases such objects into LocalCPUBackend pinned buffers
    before delegating upstream.

    Inputs: self (StorageManager), keys, memory_objs,
    transfer_spec, location. Output: the upstream batched_put
    return value (returns early on allocation failure after
    releasing partial rebases)."""
    if not self.enable_pd and self.allocator_backend is not None:
        needs_rebase = any(
            getattr(obj, 'parent_allocator', None) is None
            for obj in memory_objs
        )
        if needs_rebase:
            rebased_objs = []
            for obj in memory_objs:
                buf_obj = self.allocator_backend.allocate(
                    shape=obj.get_shape(),
                    dtype=obj.get_dtype(),
                    fmt=obj.meta.fmt,
                    eviction=True,
                    busy_loop=False,
                )
                if buf_obj is None or buf_obj.tensor is None:
                    logger.error(
                        "Failed to allocate LocalCPUBackend buffer "
                        "for hetero KV rebasing"
                    )
                    for already in rebased_objs:
                        already.ref_count_down()
                    return
                buf_obj.tensor.copy_(obj.tensor)
                rebased_objs.append(buf_obj)
                obj.ref_count_down()
            memory_objs = rebased_objs
            logger.debug(
                f"Rebased {len(rebased_objs)} external memory objects "
                f"to LocalCPUBackend pinned memory"
            )
    return _original_nvidia_batched_put(
        self, keys, memory_objs, transfer_spec=transfer_spec, location=location
    )

StorageManager.batched_put = _nvidia_rebased_batched_put
logger.info("Patched StorageManager.batched_put: rebase external memory "
            "to LocalCPUBackend pinned memory when enable_pd=False")


# ==========================================
# Monkey patching RemoteConnector.__init__
# for first_rank_in_charge (full hidden_dim)
# RemoteConnector.init_chunk_meta is inlined into
# RemoteConnector.__init__ (meta_shapes/meta_dtypes/
# full_chunk_size_bytes are set there), so we wrap __init__ and
# adjust those fields after the original init.
# ==========================================

_original_remote_connector_init = RemoteConnector.__init__
def nvidia_hetero_remote_connector_init(self, config, metadata):
    """Fix RemoteConnector chunk sizes for heterogeneous PD/DSA.

    After the upstream init: scales meta_shapes hidden dim by
    world_size for non-MLA first_rank_in_charge (full gathered
    hidden); for uint8 MLA (DSA) rebuilds meta_shapes with the
    packed MLA width plus indexer layers, and builds per-stage
    layer/indexer/single_token_size tables from the manifest for
    pp_aware_reshape_partial_chunk.

    Inputs: self (RemoteConnector), config (LMCacheEngineConfig),
    metadata (LMCacheMetadata). Output: None (fields fixed on
    self)."""
    _original_remote_connector_init(self, config, metadata)
    # RemoteConnector fields are lists:
    #   meta_shape -> meta_shapes (list), meta_dtype -> meta_dtypes (list),
    #   full_chunk_size -> full_chunk_size_bytes.
    # This deployment uses a single KV group, so [0] everywhere.
    if self.meta_shapes is not None:
        first_rank_in_charge = config.get_extra_config_value("first_rank_in_charge", False)
        # MLA does not split hidden: every rank stores the same KV,
        # no world_size factor. non-MLA (e.g. Qwen2-7B): the P side
        # gathers+concats and stores full hidden, so multiply by
        # world_size.
        if first_rank_in_charge and not metadata.use_mla:
            old_meta_shape = self.meta_shapes[0]
            old_hidden = old_meta_shape[-1]
            new_hidden = old_hidden * metadata.world_size
            new_meta_shape = torch.Size(list(old_meta_shape[:-1]) + [new_hidden])
            self.meta_shapes = [new_meta_shape]
            self.full_chunk_size_bytes = get_size_bytes(
                [new_meta_shape], [self.meta_dtypes[0]]
            )
            assert self.full_chunk_size_bytes is not None
            assert self.full_chunk_size_bytes % metadata.kv_shape[2] == 0
            self.single_token_size = self.full_chunk_size_bytes // metadata.kv_shape[2]
            logger.debug(
                "[Hetero-GPU] Patched meta_shapes for first_rank_in_charge (non-MLA): "
                "%s -> %s, full_chunk_size_bytes=%d, single_token_size=%d",
                old_meta_shape, new_meta_shape,
                self.full_chunk_size_bytes, self.single_token_size,
            )

        # DSA/GLM-5 with fp8 kv cache: MLA kv_cache is a single uint8 tensor
        # with packed layout [kv_lora_rank(fp8) + qk_rope_dim*2(bf16) + scale*4(fp32)].
        # P-side stores 656 bytes/token, not 576.
        # Also, P-side includes indexer layers in the layer count.
        # We need to patch meta_shapes, full_chunk_size_bytes, and
        # single_token_size to match P-side.
        if metadata.use_mla and metadata.kv_dtype == torch.uint8:
            # meta_shape = [kv_size, num_layer, chunk_size, num_kv_head * head_size]
            #                   [0]      [1]       [2]          [3]
            old_meta_shape = self.meta_shapes[0]
            old_num_layer = old_meta_shape[1]
            manifest = get_manifest()

            # -- PP-aware per-stage layer count tables --
            # P-side fix: model layers per stage use get_pp_indices (not //),
            # yielding [19, 20, 20, 19] for 78 layers / PP=4.
            # D-side must match: build per-stage tables and use the correct
            # single_token_size for each stage's key during reshape.
            self.pp_stage_num_layers = {}
            self.pp_stage_num_indexer = {}
            if manifest is not None:
                for stage in range(manifest.pp_stage_count):
                    self.pp_stage_num_layers[stage] = manifest.layers_of(stage)
                # meta_shapes / full_chunk_size_bytes use max for buffer allocation
                old_num_layer = max(self.pp_stage_num_layers.values())
            else:
                old_num_layer = old_meta_shape[1]
                self.pp_stage_num_layers = {0: old_num_layer}

            old_hidden = old_meta_shape[3]  # num_kv_head * head_size = 576

            # Compute packed hidden_dim_size: 512 + 128 + 16 = 656
            qk_rope_head_dim = _dsa_params["qk_rope_head_dim"] or config.get_extra_config_value("qk_rope_head_dim", 64)
            quant_block_size = _dsa_params["quant_block_size"] or config.get_extra_config_value("quant_block_size", 128)

            kv_lora_rank = _dsa_params["kv_lora_rank"] or config.get_extra_config_value("kv_lora_rank", old_hidden)
            scale_w = kv_lora_rank // quant_block_size
            new_hidden = kv_lora_rank + qk_rope_head_dim * 2 + scale_w * 4

            # Compute num_indexer_layers
            total_num_indexer_layers = _dsa_params["num_indexer_layers"]
            if total_num_indexer_layers is None:
                total_num_indexer_layers = config.get_extra_config_value("num_indexer_layers", 0)

            if manifest is not None:
                # GLM-5.3: per-stage indexer count = the manifest's
                # full-layer count from indexer_types (differs from
                # the model layer count). GLM-5 (no indexer_types):
                # equal pairs.
                idx_types = _dsa_params.get("indexer_types")
                for stage in range(manifest.pp_stage_count):
                    self.pp_stage_num_indexer[stage] = (
                        manifest.indexer_layers_of(stage, indexer_types=idx_types))
                num_indexer_layers = max(self.pp_stage_num_indexer.values())
            else:
                num_indexer_layers = total_num_indexer_layers
                self.pp_stage_num_indexer = {0: num_indexer_layers}

            new_num_layer = old_num_layer + num_indexer_layers

            new_meta_shape = torch.Size([
                old_meta_shape[0],   # kv_size
                new_num_layer,        # max(num_layer + indexer) across stages
                old_meta_shape[2],   # chunk_size
                new_hidden,           # packed hidden_dim_size
            ])
            self.meta_shapes = [new_meta_shape]
            self.full_chunk_size_bytes = get_size_bytes(
                [new_meta_shape], [self.meta_dtypes[0]]
            )
            assert self.full_chunk_size_bytes is not None
            assert self.full_chunk_size_bytes % metadata.kv_shape[2] == 0
            self.single_token_size = self.full_chunk_size_bytes // metadata.kv_shape[2]

            # Build per-stage single_token_size table for reshape_partial_chunk
            self.pp_stage_single_token_size = {}
            if manifest is not None:
                for stage in range(manifest.pp_stage_count):
                    # GLM-5.3: model and indexer layer counts differ,
                    # so sts is computed per role (model layers
                    # mla_hidden + indexer layers indexer_hidden).
                    _, indexer_hidden, _, _, _ = get_mla_packed_layout()
                    self.pp_stage_single_token_size[stage] = (
                        self.pp_stage_num_layers[stage] * new_hidden +
                        self.pp_stage_num_indexer[stage] * indexer_hidden)
                logger.info(
                    "[Hetero-GPU] PP-aware per-stage single_token_size: %s",
                    self.pp_stage_single_token_size,
                )

            logger.info(
                "[Hetero-GPU] Patched meta_shapes for DSA MLA fp8: "
                "num_layer %d -> %d (indexer=%d), hidden %d -> %d, "
                "full_chunk_size_bytes=%d, single_token_size=%d",
                old_num_layer, new_num_layer, num_indexer_layers,
                old_hidden, new_hidden,
                self.full_chunk_size_bytes, self.single_token_size,
            )

RemoteConnector.__init__ = nvidia_hetero_remote_connector_init


# ==========================================
# PP-aware reshape_partial_chunk
# ==========================================
_original_reshape_partial_chunk = RemoteConnector.reshape_partial_chunk

# Module-level stage hint: set by nvidia_pp_process_tokens_internal before
# batched_get, read by pp_aware_reshape_partial_chunk to resolve per-stage shapes.
CURRENT_GET_STAGE = None

def pp_aware_reshape_partial_chunk(self, memory_obj, bytes_read):
    """PP-aware reshape: select single_token_size by exact stage hint.

    When PP > 1 and layers are unevenly partitioned (e.g. 78 layers / PP=4
    -> [19,20,20,19]), each stage stores a different per-token byte count.
    The global single_token_size (based on max layers) would fail reshape
    for stages with fewer layers.

    memory_obj read back from MooncakeStore does not carry the pp_stage tag
    in its metadata. The caller (nvidia_pp_process_tokens_internal) knows
    the stage and records it in the module-level CURRENT_GET_STAGE before
    batched_get; we look up the exact per-stage single_token_size from that.
    If the hint is unavailable and per-stage sizes are ambiguous (multiple
    distinct values), raise so the caller fixes its call path.

    meta_shape = [kv_size, num_layer, chunk_size, hidden_dim]
                       [0]       [1]       [2]          [3]
    The buffer was allocated with max num_layer (dim[1]) but actual data
    has fewer layers for some stages. We must update dim[1] as well.
    """
    # [COMPACT-Cache] dim-concat layout: the P side uses a unified
    # row width (model + indexer sections, padding stripped),
    # derived by patch_pd_backend from the recorded layer widths
    # and stored in _pd_last_compact_read. Whole multiples of the
    # row width are passed through as-is (skipping the per-layer
    # reshape): the shape becomes [kv, 1, num_tokens, row].
    _row = int(getattr(self, "_pd_last_compact_read", 0) or 0)
    if _row > 0 and bytes_read > 0 and bytes_read % _row == 0:
        _nt = bytes_read // _row
        memory_obj.raw_data = memory_obj.raw_data.reshape(-1)[:bytes_read]
        memory_obj.meta.shape = torch.Size([1, 1, _nt, _row])
        return memory_obj
    stage_sts = getattr(self, "pp_stage_single_token_size", None)
    if stage_sts and bytes_read > 0:
        hidden_dim = memory_obj.meta.shape[3]
        hint = globals().get("CURRENT_GET_STAGE", None)
        if hint is not None and hint in stage_sts and stage_sts[hint] > 0:
            sts = stage_sts[hint]
            if bytes_read % sts != 0 or bytes_read > sts * memory_obj.meta.shape[2]:
                raise ValueError(
                    f"reshape_partial_chunk: bytes_read={bytes_read} does not "
                    f"match stage={hint} (sts={sts}, hidden={hidden_dim}); "
                    f"data likely corrupted"
                )
            shape_list = list(memory_obj.meta.shape)
            shape_list[1] = sts // hidden_dim   # per-stage num_layer
            shape_list[2] = bytes_read // sts    # actual token count
            memory_obj.raw_data = memory_obj.raw_data[:bytes_read]
            memory_obj.meta.shape = torch.Size(shape_list)
            return memory_obj
        # No hint: only proceed when unambiguous
        distinct_sts = set(v for v in stage_sts.values() if v > 0)
        if len(distinct_sts) > 1:
            raise ValueError(
                "reshape_partial_chunk: pp_stage hint is required when "
                "per-stage layer counts differ "
                f"(distinct single_token_size: {sorted(distinct_sts)}); "
                "caller must set CURRENT_GET_STAGE before batched_get"
            )
        if len(distinct_sts) == 1:
            sts = distinct_sts.pop()
            if bytes_read % sts == 0 and bytes_read <= sts * memory_obj.meta.shape[2]:
                shape_list = list(memory_obj.meta.shape)
                shape_list[1] = sts // hidden_dim
                shape_list[2] = bytes_read // sts
                memory_obj.raw_data = memory_obj.raw_data[:bytes_read]
                memory_obj.meta.shape = torch.Size(shape_list)
                return memory_obj
        # Fall through to original (will raise its own error if illegal)
    return _original_reshape_partial_chunk(self, memory_obj, bytes_read)

RemoteConnector.reshape_partial_chunk = pp_aware_reshape_partial_chunk

_original_process_tokens_internal = LMCacheEngine._process_tokens_internal

def verify_stage_obj(obj, stage, chunk_hash, start, end, worker_id):
    """[PD-VERIFY-D] 单个 stage 对象的指纹与原始数据落盘.

    从原取数循环中抽出, 供合批版逐对象调用; 语义不变: dim-concat
    布局下 stage 对象是 mooncake 接收缓冲(分配标签仍是构造期的
    理论形状, .tensor 可能不可用; 数据本身是拼接字节), 指纹取
    _pd_compact_bytes 截断后的有效字节, 与 P 侧 [PD-VERIFY-P]
    按 (chunk_hash, pp_stage) 对齐.

    输入: obj(stage 对象), stage, chunk_hash/start/end(定位与日志),
    worker_id(落盘文件名). 输出: 无(打指纹日志, 可选落盘原始
    数据)."""
    _dump_dir = os.environ.get("LMCACHE_PD_VERIFY_DUMP_DIR", "/tmp/pd_verify_dump")
    os.makedirs(_dump_dir, exist_ok=True)
    _br = int(getattr(obj, "_pd_compact_bytes", 0) or 0)
    _t = None
    if _br > 0:
        _t = compact_layout.CompactLayout.get_raw(obj)
        if _t is not None:
            _t = _t.reshape(-1)[:_br]
    else:
        try:
            _t = obj.tensor
        except Exception:
            _t = None
    if _t is not None:
        _sum = _t.contiguous().view(-1).to(torch.int64).sum().item()
        _raw = _t.contiguous().view(torch.uint8).view(-1)
        _n = _raw.numel()
        _p0 = _raw[0:8].tolist()
        _p25 = _raw[_n // 4:_n // 4 + 8].tolist()
        _p50 = _raw[_n // 2:_n // 2 + 8].tolist()
        _p75 = _raw[3 * _n // 4:3 * _n // 4 + 8].tolist()
        _pEnd = _raw[-8:].tolist()
        _bytes_read = _t.numel() * _t.element_size()
        _raw_bytes = _t.contiguous().view(torch.uint8).cpu().numpy().tobytes()
        _md5 = hashlib.md5(_raw_bytes).hexdigest()
    else:
        _sum = "None"
        _p0 = _p25 = _p50 = _p75 = _pEnd = "None"
        _bytes_read = 0
        _md5 = "None"
        _raw_bytes = b""
    logger.info(
        "[PD-VERIFY-D] stage=%d chunk_hash=%d start=%d end=%d "
        "shape=%s dtype=%s bytes_read=%d sum=%s md5=%s "
        "p0=%s p25=%s p50=%s p75=%s pEnd=%s",
        stage, chunk_hash, start, end,
        _t.shape if _t is not None else None,
        _t.dtype if _t is not None else None,
        _bytes_read, _sum, _md5,
        _p0, _p25, _p50, _p75, _pEnd,
    )
    # 原始数据落盘(需显式开启; 指纹始终打印)
    if _t is not None and _pd_verify_dump_raw_enabled():
        _cap = _pd_verify_max_bytes()
        _used = _PD_VERIFY_RAW_STATE["bytes"]
        if _PD_VERIFY_RAW_STATE["stopped"] or _used >= _cap:
            if not _PD_VERIFY_RAW_STATE["stopped"]:
                _PD_VERIFY_RAW_STATE["stopped"] = True
                logger.info(
                    "[PD-VERIFY-D-DUMP] hit the %d MB budget; "
                    "stop dumping raw data (fingerprints keep "
                    "printing)", _cap // (1024 * 1024))
        else:
            _fname = f"{_dump_dir}/d_stage{stage}_w{worker_id}_hash{chunk_hash}.bin"
            with open(_fname, "wb") as _f:
                _f.write(_raw_bytes)
            _PD_VERIFY_RAW_STATE["bytes"] = _used + len(_raw_bytes)
            logger.info("[PD-VERIFY-D-DUMP] %s bytes=%d", _fname, len(_raw_bytes))


def nvidia_pp_process_tokens_internal(self, tokens, mask, ret_mask, **kwargs):
    """PP-aware _process_tokens_internal(合批版).

    取数结构: 先列出全部 chunk, 再按 stage 整批取回(每 stage 一次
    get_block_mapping + 一次 batched_get, 往返次数 = stage 数; 旧版
    逐 chunk x 逐 stage 串行往返, 每次固定开销 ~15ms, 9 chunk x 4
    stage 时 get 段 ~550ms), 最后按 chunk 顺序组装. 命中前缀在首个
    不完整 chunk 处截断, 语义与旧版一致; 截断后已取但被丢弃的对象
    统一 ref_count_down. 非 PP(manifest 为 None)仍走原实现.

    输入: self(LMCacheEngine), tokens/mask/ret_mask(token 区间),
    kwargs(request_configs 用于 per-request key 标签).
    输出: (reordered_chunks, tot_kv_size) -- 组装后的 chunk 列表与
    总字节数; ret_mask 标记命中前缀."""
    manifest = get_manifest()
    if manifest is None:
        return _original_process_tokens_internal(self, tokens, mask, ret_mask, **kwargs)

    assert self.storage_manager is not None

    request_configs = kwargs.get("request_configs")
    t_entry = time.perf_counter()
    chunk_list = list(self.token_database.process_tokens(
        tokens=tokens, mask=mask, request_configs=request_configs))
    n_chunks = len(chunk_list)
    t_tokdb = time.perf_counter()
    if os.environ.get("PD_DEBUG_LOG", "0") == "1":
        logger.info(
            "[PD-LOAD-TRACE] entry->tokdb=%.1fms n_chunks=%d",
            (t_tokdb - t_entry) * 1000.0, n_chunks)

    # ---- 1. 按 stage 合批取回: stage_objs[i][s] = 第 i chunk 的 s stage 对象 ----
    # 各 stage 批次之间无数据依赖, 用线程池并行提交:
    # batched_get_blocking 经 asyncio.run_coroutine_threadsafe 提交到
    # 共享 event loop, mooncake C++ batch_get_into 在独立线程做 RDMA,
    # 多 stage 并发后网络传输重叠, get 段从串行 stage 数 x 批次耗时
    # 降为 max(单批耗时) + 调度开销
    stage_objs = [[None] * manifest.pp_stage_count for _ in chunk_list]

    def fetch_stage(stage):
        """取回一个 stage 的全部 chunk 对象.

        输入: stage 编号. 输出: (stage, [obj 或 None] x n_chunks)."""
        rc = dict(request_configs or {})
        rc["lmcache.tag.pp_stage"] = str(stage)
        blocks_for_stage = []
        idx_of = {}
        for i, (start, end, base_key) in enumerate(chunk_list):
            key = self.token_database._make_key_by_hash(
                base_key.chunk_hash, rc)
            idx_of[key.to_string()] = i
            blocks_for_stage.append((key, start, end))
        # get_block_mapping: 批量 contains 定位各 key 所在 backend,
        # 避免 LocalCPUBackend 对不存在 key 返回 [None] 短路
        t_map = time.perf_counter()
        block_mapping = self.storage_manager.get_block_mapping(
            blocks_for_stage)
        map_ms = (time.perf_counter() - t_map) * 1000.0
        t_get = time.perf_counter()
        stage_results = [None] * n_chunks
        for location, blocks in block_mapping.items():
            objs = self.storage_manager.batched_get(
                keys=[k for k, _, _ in blocks], location=location)
            if not objs:
                continue
            for (key, _, _), obj in zip(blocks, objs):
                if obj is None:
                    continue
                i = idx_of.get(key.to_string())
                if i is not None:
                    stage_results[i] = obj
        get_ms = (time.perf_counter() - t_get) * 1000.0
        if os.environ.get("PD_DEBUG_LOG", "0") == "1":
            logger.info(
                "[PD-GET-STAGE] stage=%d map=%.1fms get=%.1fms keys=%d",
                stage, map_ms, get_ms, n_chunks)
        return stage, stage_results

    t_pool = t_tokdb
    pool_ms = 0.0
    if n_chunks > 0:
        from concurrent.futures import ThreadPoolExecutor
        t_pool = time.perf_counter()
        with ThreadPoolExecutor(
                max_workers=manifest.pp_stage_count) as executor:
            futures = [
                executor.submit(fetch_stage, s)
                for s in range(manifest.pp_stage_count)
            ]
            for future in futures:
                stage, results = future.result()
                for i, obj in enumerate(results):
                    if obj is not None:
                        stage_objs[i][stage] = obj
        pool_ms = (time.perf_counter() - t_pool) * 1000.0
        if os.environ.get("PD_DEBUG_LOG", "0") == "1":
            logger.info(
                "[PD-GET-POOL] chunks=%d stages=%d wall=%.1fms",
                n_chunks, manifest.pp_stage_count, pool_ms)

    # ---- 2. 按 chunk 顺序组装; 首个不完整 chunk 处截断 ----
    tot_kv_size = 0
    reordered_chunks = []
    first_failed_start = None
    failed_idx = n_chunks
    pd_verify = os.environ.get("LMCACHE_PD_VERIFY", "0") == "1"
    worker_id = getattr(self.metadata, "worker_id", 0)
    t_asm = time.perf_counter()
    for i, (start, end, base_key) in enumerate(chunk_list):
        objs = stage_objs[i]
        if any(o is None for o in objs):
            miss_stage = next(
                s for s, o in enumerate(objs) if o is None)
            logger.warning(
                "The cache block is in the storage, but it can't be "
                "retrieved (pp_stage=%d, start=%d)", miss_stage, start,
            )
            first_failed_start = start
            failed_idx = i
            break

        def verify_chunk(objs, base_key, start, end, full_obj):
            """PD 校验: 各 stage 指纹 + 组装后指纹(仅 LMCACHE_PD_VERIFY=1)."""
            for s in range(manifest.pp_stage_count):
                verify_stage_obj(
                    objs[s], s, base_key.chunk_hash, start, end, worker_id)
            # ---- [PD-VERIFY-D-ASM] D 侧组装后指纹 ----
            # sum 应约等于各 stage sum 之和
            asm_t = full_obj.tensor
            if asm_t is not None:
                asm_sum = asm_t.contiguous().view(-1).to(torch.int64).sum().item()
                asm_raw = asm_t.contiguous().view(torch.uint8).view(-1)
                asm_n = asm_raw.numel()
                ap0 = asm_raw[0:8].tolist()
                ap25 = asm_raw[asm_n // 4:asm_n // 4 + 8].tolist()
                ap50 = asm_raw[asm_n // 2:asm_n // 2 + 8].tolist()
                ap75 = asm_raw[3 * asm_n // 4:3 * asm_n // 4 + 8].tolist()
                apEnd = asm_raw[-8:].tolist()
            else:
                asm_sum = "None"
                ap0 = ap25 = ap50 = ap75 = apEnd = "None"
            logger.info(
                "[PD-VERIFY-D-ASM] chunk_hash=%d start=%d end=%d "
                "assembled_shape=%s assembled_bytes=%d assembled_sum=%s "
                "p0=%s p25=%s p50=%s p75=%s pEnd=%s stages=%d",
                base_key.chunk_hash, start, end,
                asm_t.shape if asm_t is not None else None,
                full_obj.get_size(), asm_sum,
                ap0, ap25, ap50, ap75, apEnd, manifest.pp_stage_count,
            )

    # 截断点之前的前缀并行组装: 目的地 = 复用的 pinned arena 分片
    # (torch.cat 到 pageable 单线程 ~1.8GB/s; 分片 copy_ 多线程
    # 并行 + pinned 源/目的可达 10GB/s 级, 且下游 H2D 从 pinned 走
    # 快速路径)
    asm_targets = chunk_list[:failed_idx]
    full_objs: list = [None] * len(asm_targets)
    if asm_targets:
        row_total = compact_row_total()
        arena_dest = None
        if row_total is not None:
            arena_bytes = sum(
                end - start
                for start, end, bk in asm_targets) * row_total
            arena_dest = assembly_arena_get(arena_bytes)
        if arena_dest is not None:
            dest_slices: list = [None] * len(asm_targets)
            off = 0
            for j, (start, end, bk) in enumerate(asm_targets):
                sz = (end - start) * row_total
                dest_slices[j] = arena_dest[off: off + sz]
                off += sz

            def assemble_one(j):
                """组装第 j 个 chunk 并释放其 stage 对象引用.

                输入: chunk 序号. 输出: 组装后的 MemoryObj."""
                start, end, base_key = asm_targets[j]
                objs = stage_objs[j]
                full_obj = assemble_pp_stages(
                    [(s, objs[s]) for s in range(manifest.pp_stage_count)],
                    self.metadata.kv_dtype,
                    dest=dest_slices[j])
                if pd_verify:
                    verify_chunk(
                        objs, base_key, start, end, full_obj)
                for o in objs:
                    o.ref_count_down()
                return full_obj

            from concurrent.futures import ThreadPoolExecutor
            n_workers = min(8, len(asm_targets))
            if n_workers > 1:
                with ThreadPoolExecutor(max_workers=n_workers) as pool:
                    full_objs = list(
                        pool.map(assemble_one, range(len(asm_targets))))
            else:
                full_objs = [assemble_one(j)
                              for j in range(len(asm_targets))]
        else:
            for j, (start, end, base_key) in enumerate(asm_targets):
                objs = stage_objs[j]
                full_objs[j] = assemble_pp_stages(
                    [(s, objs[s]) for s in range(manifest.pp_stage_count)],
                    self.metadata.kv_dtype)
                if pd_verify:
                    verify_chunk(
                        objs, base_key, start, end, full_objs[j])
                for o in objs:
                    o.ref_count_down()

        for j, (start, end, base_key) in enumerate(asm_targets):
            full_obj = full_objs[j]
            reordered_chunks.append((base_key, full_obj, start, end))
            tot_kv_size += full_obj.get_size()
            ret_mask[start:end] = True

    if first_failed_start is not None:
        ret_mask[first_failed_start:] = False
        reordered_chunks = [
            (key, memory_obj, start, end)
            for key, memory_obj, start, end in reordered_chunks
            if end < first_failed_start
        ]
        # 释放截断后被丢弃的已取对象(失败 chunk 的部分 stage 及其后
        # 全部 chunk; 旧版串行取数在失败处即停无此浪费, 合批版需显式
        # 回收)
        for j in range(failed_idx, n_chunks):
            for s, o in enumerate(stage_objs[j]):
                if o is not None:
                    o.ref_count_down()
                    stage_objs[j][s] = None
    if os.environ.get("PD_DEBUG_LOG", "0") == "1":
        logger.info(
            "[PD-ASSEMBLE] chunks=%d assembled=%d ms=%.1f",
            n_chunks, len(reordered_chunks),
            (time.perf_counter() - t_asm) * 1000.0)
        logger.info(
            "[PD-LOAD-TRACE] tokdb=%.1f pool=%.1f asm=%.1f total=%.1f",
            (t_pool - t_tokdb) * 1000.0 if n_chunks > 0 else 0.0,
            pool_ms,
            (time.perf_counter() - t_asm) * 1000.0,
            (time.perf_counter() - t_entry) * 1000.0)
    # engine 属性盖章: adapter 层计时器用它对照 load 段内部的进程分
    self._pd_last_load_ms = (
        (t_tokdb - t_entry) * 1000.0,
        (time.perf_counter() - t_entry) * 1000.0)
    return reordered_chunks, tot_kv_size

LMCacheEngine._process_tokens_internal = nvidia_pp_process_tokens_internal


# ---- 拼装目的地 pinned arena(模块级, 只增不减) ----
# torch.cat 每次为 8 chunk x 55MB 重新分配 pageable 张量, 释放回分配器
# 造成 page 抖动; 预留 pinned arena 分片复用后, 源(mooncake 接收缓冲)
# 与目的地均为 pinned, 拷贝走高带宽路径, 且下游 H2D 免 staged copy.
ASSEMBLY_ARENA = {"buf": None, "bytes": 0}


def assembly_arena_get(nbytes):
    """取拼装目的地缓冲(1D uint8 pinned, numel >= nbytes).

    输入: 需要的字节数. 输出: 张量(不足时按 64MiB 向上取整重新预留,
    旧缓冲由调用方此前返回的对象持有引用, 扩容时自然释放)."""
    if nbytes <= 0:
        return None
    nbytes = ((nbytes + (64 << 20) - 1) // (64 << 20)) * (64 << 20)
    if ASSEMBLY_ARENA["buf"] is None or ASSEMBLY_ARENA["bytes"] < nbytes:
        # vLLM 前向线程处于 torch.inference_mode: 若不显式退出,
        # arena 会成为 inference 张量, 之后组装线程池(非 inference
        # 上下文)的 copy_ 原地写会被拒绝
        with torch.inference_mode(False):
            ASSEMBLY_ARENA["buf"] = torch.empty(
                nbytes, dtype=torch.uint8, pin_memory=True)
        ASSEMBLY_ARENA["bytes"] = nbytes
        logger.info(
            "[ASSEMBLY-ARENA] grown to %d MiB", nbytes >> 20)
    return ASSEMBLY_ARENA["buf"]


# ==========================================
# Monkey patching TokenDatabase._make_key_by_hash
# ==========================================
# Match the P side: with a pp_stage tag the worker_id collapses to
# 0 and the stage dimension is carried by the tag, so P-side
# written keys and D-side queried keys are identical (otherwise
# the D side would never find the P side's stored KV).
from lmcache.v1.token_database import TokenDatabase

_nvidia_orig_make_key = TokenDatabase._make_key_by_hash


def _nvidia_pp_make_key(self, chunk_hash, request_configs=None):
    """Build a cache key, collapsing parallel layout for pp_stage
    tags.

    With a pp_stage tag in request_configs, world_size/worker_id
    are forced to 1/0 so the key is independent of the parallel
    layout, matching the P side exactly.

    Inputs: self (TokenDatabase), chunk_hash, request_configs.
    Output: the built CacheEngineKey."""
    key = _nvidia_orig_make_key(self, chunk_hash, request_configs)
    # Match the P side: with a pp_stage tag the
    # world_size/worker_id collapse to 1/0, making the key
    # layout-independent.
    if request_configs and "lmcache.tag.pp_stage" in request_configs:
        key.world_size = 1
        key.worker_id = 0
    return key


TokenDatabase._make_key_by_hash = _nvidia_pp_make_key

# ==========================================
# Monkey patching mooncakestore connector setup
# ==========================================
# mooncake's dict-style setup() expects different key names than
# the ones carried in the config:
#   master_server_address -> master_server_addr
#   device_name           -> rdma_devices
# Unknown keys are silently ignored => the master address is lost
# => client init fails (setup still returns success, surfacing as
# "Client not available" / is_exist returning -600), so KV can be
# neither stored nor retrieved. Align the key names to mooncake's
# dict API; fall back to the positional overload when mooncake is
# too old to have the dict API.
from lmcache.v1.storage_backend.connector import mooncakestore_connector


def _nvidia_setup_mooncake_store(store, config) -> None:
    """Setup a mooncake store with config keys aligned to its API.

    Renames master_server_address -> master_server_addr and
    device_name -> rdma_devices, then calls store.setup with the
    dict; falls back to the positional overload on TypeError.

    Inputs: store (mooncake transfer engine wrapper), config
    (LMCacheEngineConfig carrying setup_config). Output: None."""
    cfg = dict(getattr(config, "setup_config", None) or {})
    if "master_server_addr" not in cfg and "master_server_address" in cfg:
        cfg["master_server_addr"] = cfg["master_server_address"]
    if "rdma_devices" not in cfg and "device_name" in cfg:
        cfg["rdma_devices"] = cfg["device_name"]

    def _i(key, default=0):
        """Read an int from cfg with a default.

        Input: key (str), default. Output: the int value."""
        try:
            return int(cfg.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    try:
        store.setup(cfg)
    except TypeError:
        # Old mooncake only has the positional overload.
        store.setup(
            cfg.get("local_hostname", ""),
            cfg.get("metadata_server", ""),
            _i("global_segment_size"),
            _i("local_buffer_size"),
            cfg.get("protocol", "tcp"),
            cfg.get("rdma_devices", "") or cfg.get("device_name", ""),
            cfg.get("master_server_addr", "") or cfg.get("master_server_address", ""),
        )


mooncakestore_connector.setup_mooncake_store = _nvidia_setup_mooncake_store

# The lookup client bound setup_mooncake_store via from-import (it
# holds the function object itself), so replacing the source module
# attribute does not affect it; replace its module attribute too.
try:
    from lmcache.v1.lookup_client import mooncake_lookup_client

    mooncake_lookup_client.setup_mooncake_store = _nvidia_setup_mooncake_store
except Exception as e:
    logger.warning("Failed to patch mooncake_lookup_client.setup_mooncake_store: %s", e)
