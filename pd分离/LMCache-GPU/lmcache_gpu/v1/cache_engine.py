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
from lmcache_gpu.v1.pp_hetero.d_assembler import assemble_two_stages
from vllm.distributed.utils import get_pp_indices

logger = init_logger(__name__)

# ---- LMCACHE_PD_VERIFY 原始数据落盘控制 ----
# 指纹（sum/md5/前后若干字节）始终输出，体积可忽略；原始 chunk 数据体积大
# （每 chunk 数 MB ~ 数十 MB），改为按需开启并受总字节上限约束。
_PD_VERIFY_RAW_STATE = {"bytes": 0, "stopped": False}


def _pd_verify_dump_raw_enabled() -> bool:
    """是否落盘原始 chunk 数据（默认否，仅留指纹）。"""
    return os.environ.get("LMCACHE_PD_VERIFY_DUMP_RAW", "0") == "1"


def _pd_verify_max_bytes() -> int:
    """原始数据落盘总上限（MB），超出后停止写盘（指纹继续输出）。"""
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
            })
            logger.info(
                "DSA params from vllm_config: kv_lora_rank=%s, qk_rope_head_dim=%s, "
                "quant_block_size=%s, num_indexer_layers=%s",
                kv_lora_rank, qk_rope_head_dim,
                quant_block_size, num_indexer_layers,
            )
    except Exception as e:
        logger.debug("Failed to extract DSA params from vllm_config: %s", e)


def get_mla_packed_layout():
    """Compute the fp8_ds_mla packed layout sizes from the DSA params.

    Returns (mla_hidden, indexer_hidden, fp8_size, scales_size, kpe_size):
      mla_hidden    = kv_lora_rank + 2*qk_rope_head_dim + 4*scale_w  (e.g. 656)
      indexer_hidden = indexer_head_dim + 4                            (e.g. 132)
    All values derive from the model config captured in dsa_params; no
    hardcoded numbers.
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
    if hasattr(key, "to_string"):
        text = key.to_string()
    else:
        text = str(key)
    return text if len(text) <= 160 else text[:157] + "..."


def _install_retrieve_backend_trace() -> None:
    if getattr(StorageManager, "_hetero_retrieve_backend_trace_patched", False):
        return

    def traced_batched_get(self, keys, location=None):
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
    # ---- PP hetero: 必须在 _original_init 之前初始化 manifest ----
    # _original_init 内部会构造 StorageManager -> RemoteBackend ->
    # RemoteConnector.init_chunk_meta，后者读取 manifest 来决定单 stage 层数。
    _md = args[1] if len(args) > 1 else kwargs.get("metadata")
    if _md is not None and _md.kv_shape is not None:
        # kv_shape[0] 是整模型层数（D 端 PP=1 跑全部层）
        # manifest 用它按 PP_STAGE_COUNT 切成 per-stage 层数，
        # 供 init_chunk_meta 和 assemble_two_stages 使用
        init_manifest_from_env(_md.kv_shape[0])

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
        # ---- PP hetero: manifest 已在 _original_init 前初始化；这里仅打日志 ----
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
    2. Broadcast each shard (iteratively) — all ranks receive,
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
        # 层位置映射跟随对象过广播：leader 留在 GPU 上的拼接后 KV 数据
        # （广播发送用）通过共享 meta 继承；其余 worker 的重建对象需经一次额外
        # 对象广播重新设置（core 的 to_dict 不含自定义属性）。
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
# standalone RemoteConnector.init_chunk_meta 已内联进 RemoteConnector.__init__
# (meta_shapes/meta_dtypes/full_chunk_size_bytes 在其中设置)，因此包裹 __init__
# 并在原始 init 之后调整这些字段。
# ==========================================

_original_remote_connector_init = RemoteConnector.__init__
def nvidia_hetero_remote_connector_init(self, config, metadata):
    _original_remote_connector_init(self, config, metadata)
    # RemoteConnector 字段已 list 化并更名:
    #   meta_shape -> meta_shapes (list), meta_dtype -> meta_dtypes (list),
    #   full_chunk_size -> full_chunk_size_bytes.
    # This deployment uses a single KV group, so [0] everywhere.
    if self.meta_shapes is not None:
        first_rank_in_charge = config.get_extra_config_value("first_rank_in_charge", False)
        # MLA 不拆分 hidden，所有 rank 存相同 KV，不需要乘 world_size
        # 非 MLA (e.g. Qwen2-7B) P-side gather+cat 后存 full hidden，需要乘 world_size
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
                # P-side fix: indexer layers per stage also use get_pp_indices
                for stage in range(manifest.pp_stage_count):
                    idx_start, idx_end = get_pp_indices(
                        total_num_indexer_layers, stage, manifest.pp_stage_count)
                    self.pp_stage_num_indexer[stage] = idx_end - idx_start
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
                    stage_total = (self.pp_stage_num_layers[stage] +
                                    self.pp_stage_num_indexer[stage])
                    self.pp_stage_single_token_size[stage] = stage_total * new_hidden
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
    → [19,20,20,19]), each stage stores a different per-token byte count.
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
    # [COMPACT-Cache] dim 拼接布局：P 侧统一行宽（每 stage 的 model 段+indexer
    # 段去 padding，行宽由 patch_pd_backend 按 记录ed 层宽推导并记录在
    # _pd_last_compact_read）。字节数为传输行宽整数倍时原样返回（跳过按层 reshape）：形状改 [kv, 1, num_tokens, row]。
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

def nvidia_pp_process_tokens_internal(self, tokens, mask, ret_mask, **kwargs):
    """PP-aware _process_tokens_internal.

    每个 chunk要从所有 stage 取回 per-stage memory_obj,拼成完整 layer 视图。
    非 PP(manifest is None)直接走原实现。
    """
    manifest = get_manifest()
    if manifest is None:
        return _original_process_tokens_internal(self, tokens, mask, ret_mask, **kwargs)

    assert self.storage_manager is not None

    tot_kv_size = 0
    reordered_chunks = []
    request_configs = kwargs.get("request_configs")

    last_failed_block_start = None
    # 逐 chunk：对每个 stage 生成带 pp_stage tag 的 key 并 get
    for start, end, base_key in self.token_database.process_tokens(
        tokens=tokens, mask=mask, request_configs=request_configs,
    ):
        stage_objs = []
        miss = False
        for stage in range(manifest.pp_stage_count):
            rc = dict(request_configs or {})
            rc["lmcache.tag.pp_stage"] = str(stage)
            key = self.token_database._make_key_by_hash(base_key.chunk_hash, rc)
            # Mirror original _process_tokens_internal: use get_block_mapping
            # to find which backend contains this key (via batched_contains),
            # then batched_get with location= to avoid LocalCPUBackend
            # short-circuiting on [None] when the key is not in LocalCPUBackend.
            block_mapping = self.storage_manager.get_block_mapping(
                [(key, start, end)]
            )
            obj = None
            # Record the current stage so reshape_partial_chunk can pick
            # the exact per-stage single_token_size (avoids divisor ambiguity).
            # Module-level global: reshape_partial_chunk is patched on
            # RemoteConnector, a different object from storage_manager.
            global CURRENT_GET_STAGE
            CURRENT_GET_STAGE = stage
            for location, blocks in block_mapping.items():
                objs = self.storage_manager.batched_get(
                    keys=[k for k, _, _ in blocks], location=location,
                )
                if objs and objs[0] is not None:
                    obj = objs[0]
                    break
            CURRENT_GET_STAGE = None
            if obj is None:
                logger.warning(
                    "The cache block is in the storage, but it can't be retrieved "
                    "(pp_stage=%d, start=%d)", stage, start,
                )
                miss = True
                # 释放本 chunk 已取的 stage 分片
                for _, o in stage_objs:
                    o.ref_count_down()
                break
            stage_objs.append((stage, obj))

            # ---- [PD-VERIFY-D] D-side per-stage KV fingerprint after get ----
            # Cross-check against P-side [PD-VERIFY-P] by (chunk_hash, pp_stage).
            # dim 拼接布局下 stage obj 是 mooncake 接收缓冲（分配标签仍是
            # 构造期理论形状，.tensor 可能不可用；数据本身是拼接字节），
            # 指纹取 _pd_compact_bytes 截断的有效字节，与 P 侧对齐。
            if os.environ.get("LMCACHE_PD_VERIFY", "0") == "1":
                import hashlib
                _dump_dir = os.environ.get("LMCACHE_PD_VERIFY_DUMP_DIR", "/tmp/pd_verify_dump")
                os.makedirs(_dump_dir, exist_ok=True)
                _br = int(getattr(obj, "_pd_compact_bytes", 0) or 0)
                _t = None
                if _br > 0:
                    from lmcache_gpu.v1.patch_pd_backend import _pd_get_raw as _pd_gr
                    _t = _pd_gr(obj)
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
                    _p25 = _raw[_n//4:_n//4+8].tolist()
                    _p50 = _raw[_n//2:_n//2+8].tolist()
                    _p75 = _raw[3*_n//4:3*_n//4+8].tolist()
                    _pEnd = _raw[-8:].tolist()
                    _bytes_read = _t.numel() * _t.element_size()
                    _raw_bytes = _t.contiguous().view(torch.uint8).cpu().numpy().tobytes()
                    _md5 = hashlib.md5(_raw_bytes).hexdigest()
                else:
                    _sum = "None"
                    _p0=_p25=_p50=_p75=_pEnd="None"
                    _bytes_read = 0
                    _md5 = "None"
                    _raw_bytes = b""
                logger.info(
                    "[PD-VERIFY-D] stage=%d chunk_hash=%d start=%d end=%d "
                    "shape=%s dtype=%s bytes_read=%d sum=%s md5=%s "
                    "p0=%s p25=%s p50=%s p75=%s pEnd=%s",
                    stage, base_key.chunk_hash, start, end,
                    _t.shape if _t is not None else None,
                    _t.dtype if _t is not None else None,
                    _bytes_read, _sum, _md5,
                    _p0, _p25, _p50, _p75, _pEnd,
                )
                # dump full data（按需 + 受上限约束；指纹始终保留）
                if _t is not None and _pd_verify_dump_raw_enabled():
                    _cap = _pd_verify_max_bytes()
                    _used = _PD_VERIFY_RAW_STATE["bytes"]
                    if _PD_VERIFY_RAW_STATE["stopped"] or _used >= _cap:
                        if not _PD_VERIFY_RAW_STATE["stopped"]:
                            _PD_VERIFY_RAW_STATE["stopped"] = True
                            logger.info(
                                "[PD-VERIFY-D-DUMP] 达到上限 %d MB，停止落盘原始数据"
                                "（指纹继续输出）", _cap // (1024 * 1024))
                    else:
                        _worker_id = getattr(self, "metadata", None) and self.metadata.worker_id or 0
                        _fname = f"{_dump_dir}/d_stage{stage}_w{_worker_id}_hash{base_key.chunk_hash}.bin"
                        with open(_fname, "wb") as _f:
                            _f.write(_raw_bytes)
                        _PD_VERIFY_RAW_STATE["bytes"] = _used + len(_raw_bytes)
                        logger.info("[PD-VERIFY-D-DUMP] %s bytes=%d", _fname, len(_raw_bytes))

        if miss:
            if last_failed_block_start is None or last_failed_block_start < start:
                last_failed_block_start = start
            # 前缀不连续，后续 chunk 不再处理
            break

        full_obj = assemble_two_stages(stage_objs, self.metadata.kv_dtype)

        # ---- [PD-VERIFY-D-ASM] D-side assembled KV fingerprint ----
        # sum should approximately equal the sum of all stage sums.
        if os.environ.get("LMCACHE_PD_VERIFY", "0") == "1":
            _asm_t = full_obj.tensor
            if _asm_t is not None:
                _asm_sum = _asm_t.contiguous().view(-1).to(torch.int64).sum().item()
                _asm_raw = _asm_t.contiguous().view(torch.uint8).view(-1)
                _asm_n = _asm_raw.numel()
                _ap0 = _asm_raw[0:8].tolist()
                _ap25 = _asm_raw[_asm_n//4:_asm_n//4+8].tolist()
                _ap50 = _asm_raw[_asm_n//2:_asm_n//2+8].tolist()
                _ap75 = _asm_raw[3*_asm_n//4:3*_asm_n//4+8].tolist()
                _apEnd = _asm_raw[-8:].tolist()
            else:
                _asm_sum = "None"
                _ap0=_ap25=_ap50=_ap75=_apEnd="None"
            logger.info(
                "[PD-VERIFY-D-ASM] chunk_hash=%d start=%d end=%d "
                "assembled_shape=%s assembled_bytes=%d assembled_sum=%s "
                "p0=%s p25=%s p50=%s p75=%s pEnd=%s stages=%d",
                base_key.chunk_hash, start, end,
                _asm_t.shape if _asm_t is not None else None,
                full_obj.get_size(), _asm_sum,
                _ap0, _ap25, _ap50, _ap75, _apEnd, len(stage_objs),
            )

        # 拼接后释放分片引用
        for _, o in stage_objs:
            o.ref_count_down()
        reordered_chunks.append((base_key, full_obj, start, end))
        tot_kv_size += full_obj.get_size()
        ret_mask[start:end] = True

    if last_failed_block_start is not None:
        ret_mask[last_failed_block_start:] = False
        reordered_chunks = [
            (key, memory_obj, start, end)
            for key, memory_obj, start, end in reordered_chunks
            if end < last_failed_block_start
        ]
    return reordered_chunks, tot_kv_size

LMCacheEngine._process_tokens_internal = nvidia_pp_process_tokens_internal


# ==========================================
# Monkey patching TokenDatabase._make_key_by_hash
# ==========================================
# 与 P 端保持一致：带 pp_stage tag 时把 worker_id 归 0，stage 维度由 tag 区分。
# 这样 P 端写入的 key 与 D 端查询的 key 完全一致（否则 D 端查不到 P 存的 KV）。
from lmcache.v1.token_database import TokenDatabase

_nvidia_orig_make_key = TokenDatabase._make_key_by_hash


def _nvidia_pp_make_key(self, chunk_hash, request_configs=None):
    key = _nvidia_orig_make_key(self, chunk_hash, request_configs)
    # 与 P 端 保持一致：带 pp_stage tag 时 world_size/worker_id 归 1/0，key 与并行布局无关。
    if request_configs and "lmcache.tag.pp_stage" in request_configs:
        key.world_size = 1
        key.worker_id = 0
    return key


TokenDatabase._make_key_by_hash = _nvidia_pp_make_key

# ==========================================
# Monkey patching mooncakestore connector setup
# ==========================================
# mooncake 的 dict 版 setup() 认识的 key 名与 LMCache 0.5.6 传入的不一致：
#   master_server_address -> master_server_addr
#   device_name           -> rdma_devices
# 不认识的 key 会被静默忽略 => master 地址丢失 => client 初始化失败
# （setup 仍返回成功，表现为 "Client not available" / is_exist 返回 -600），
# 于是 KV 既存不进也取不到。这里把 key 名对齐到 mooncake 的 dict API；
# 若 mooncake 太老没有 dict API，则回退到 positional 重载。
import lmcache.v1.storage_backend.connector.mooncakestore_connector as _mc_conn


def _nvidia_setup_mooncake_store(store, config) -> None:
    cfg = dict(getattr(config, "setup_config", None) or {})
    if "master_server_addr" not in cfg and "master_server_address" in cfg:
        cfg["master_server_addr"] = cfg["master_server_address"]
    if "rdma_devices" not in cfg and "device_name" in cfg:
        cfg["rdma_devices"] = cfg["device_name"]

    def _i(key, default=0):
        try:
            return int(cfg.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    try:
        store.setup(cfg)
    except TypeError:
        # 老版 mooncake 只有 positional 重载
        store.setup(
            cfg.get("local_hostname", ""),
            cfg.get("metadata_server", ""),
            _i("global_segment_size"),
            _i("local_buffer_size"),
            cfg.get("protocol", "tcp"),
            cfg.get("rdma_devices", "") or cfg.get("device_name", ""),
            cfg.get("master_server_addr", "") or cfg.get("master_server_address", ""),
        )


_mc_conn.setup_mooncake_store = _nvidia_setup_mooncake_store

# lookup client 用 from-import 绑定了 setup_mooncake_store（绑定的是函数对象，
# 替换原模块属性对它无效），这里把它的模块属性也替换掉。
try:
    import lmcache.v1.lookup_client.mooncake_lookup_client as _mc_lookup_client

    _mc_lookup_client.setup_mooncake_store = _nvidia_setup_mooncake_store
except Exception as e:
    logger.warning("Failed to patch mooncake_lookup_client.setup_mooncake_store: %s", e)
