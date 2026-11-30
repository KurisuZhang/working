# SPDX-License-Identifier: Apache-2.0

import asyncio
import threading
import time
import torch
import zmq
from lmcache.logging import init_logger
from lmcache.v1.metadata import LMCacheMetadata
from lmcache.v1.config import LMCacheEngineConfig
from lmcache.v1.memory_management import MemoryFormat
from lmcache.v1.memory_allocators.paged_cpu_gpu_memory_allocator import (
    PagedCpuGpuMemoryAllocator,
)
from lmcache.v1.transfer_channel.transfer_utils import get_correct_device

import lmcache.v1.storage_backend.pd_backend as pd_backend_module
from lmcache.v1.storage_backend.pd_backend import PDBackend
import lmcache.v1.transfer_channel as transfer_channel_module
from lmcache.integration.vllm.utils import get_size_bytes
from lmcache.v1.storage_backend.storage_manager import StorageManager
from lmcache_gpu.v1.pp_hetero.manifest import get_manifest
from lmcache_gpu.v1.transfer_channel.mooncake_channel import MooncakeChannel

logger = init_logger(__name__)


# -------------------------------------------------------------------------
# CreateTransferChannel (to support "mooncake")
# -------------------------------------------------------------------------
_original_create_transfer_channel = transfer_channel_module.CreateTransferChannel

def _patched_create_transfer_channel(channel_type: str, *args, **kwargs):
    if channel_type == "mooncake":
        return MooncakeChannel(*args, **kwargs)
    return _original_create_transfer_channel(channel_type, *args, **kwargs)

transfer_channel_module.CreateTransferChannel = _patched_create_transfer_channel

# -------------------------------------------------------------------------
# PDBackend Allocator Initialization
# -------------------------------------------------------------------------
def _patched_initialize_allocator(
    self, config: LMCacheEngineConfig, metadata: LMCacheMetadata
) -> PagedCpuGpuMemoryAllocator:
    corrected_device = get_correct_device(
        config.pd_buffer_device,
        metadata.worker_id,
    )
    
    paged_mem_allocator = PagedCpuGpuMemoryAllocator()
    
    # Auto-align the buffer size to avoid AssertionError in PagedTensorMemoryAllocator
    # Calculate the full shape (gathered from all TPUs/GPUs)
    tp_size = metadata.world_size
    manifest = get_manifest()
    num_layers = metadata.kv_shape[0]
    if manifest is not None:
        num_layers = manifest.layers_of(0)   # 单 stage 层数（假设两 stage 相等）
    kv_size = metadata.kv_shape[1]
    chunk_size = metadata.kv_shape[2]
    num_kv_head = metadata.kv_shape[3]
    head_size = metadata.kv_shape[4]

    if metadata.use_mla:
        # MLA: the latent is replicated across all TP ranks (not split),
        # so each page only needs per-rank hidden_dim.
        full_hidden_dim = num_kv_head * head_size
    else:
        # non-MLA: KV heads are split across TP ranks and P-side gathers
        # all shards before storing, so each page needs full hidden_dim.
        full_hidden_dim = num_kv_head * head_size * tp_size
    full_shape = torch.Size([kv_size, num_layers, chunk_size, full_hidden_dim])
    
    # LMCache 0.5.6: get_size_bytes / init_*_memory_allocator take lists.
    align_bytes = get_size_bytes([full_shape], [metadata.kv_dtype])
    aligned_buffer_size = (config.pd_buffer_size // align_bytes) * align_bytes

    if aligned_buffer_size == 0:
        raise ValueError(f"pd_buffer_size {config.pd_buffer_size} is smaller than one chunk ({align_bytes} bytes).")

    if config.transfer_channel == "mooncake" and corrected_device != "cpu":
        raise ValueError(
            f"MooncakeChannel only supports CPU tensors! "
            f"Expected pd_buffer_device to be 'cpu', got '{corrected_device}'"
        )

    if corrected_device == "cpu":
        logger.info(f"Initializing CPU Pinned Memory Allocator for PDBackend (Monkey Patched), aligned size: {aligned_buffer_size}")
        paged_mem_allocator.init_cpu_memory_allocator(
            aligned_buffer_size,
            [full_shape],
            [metadata.kv_dtype],
            MemoryFormat.KV_2LTD,
        )
        self.allocator_type = "cpu"
    else:
        logger.info(f"Setting cuda device to {corrected_device} (Monkey Patched), aligned size: {aligned_buffer_size}")
        torch.cuda.set_device(corrected_device)
        paged_mem_allocator.init_gpu_memory_allocator(
            aligned_buffer_size,
            [full_shape],
            [metadata.kv_dtype],
            MemoryFormat.KV_2LTD,
            corrected_device,
        )
        self.allocator_type = "gpu"

    return paged_mem_allocator

# NOTE: the old PDBackend.allocate / batched_allocate replacements were
# deleted — LMCache 0.5.6's native implementations already dispatch cpu/gpu
# via self.corrected_device, which the patched __init__ sets correctly.

PDBackend.initialize_allocator = _patched_initialize_allocator

# -------------------------------------------------------------------------
# PDBackend.batched_submit_put_task
# Fixes LMCache native bug where receiver crashes if store() is called
# -------------------------------------------------------------------------
_original_batched_submit_put_task = PDBackend.batched_submit_put_task

def _patched_batched_submit_put_task(
    self, keys, memory_objs, transfer_spec=None, on_complete_callback=None
):
    if self.pd_config.role == "receiver":
        # Receivers do not send KV cache, ignore put tasks
        return
    if transfer_spec is None:
        return

    # Ensure data is in PDBackend's registered buffer before Mooncake transfer
    rebased_objs = []
    for mem_obj in memory_objs:
        buf_obj = self.allocate(
            mem_obj.get_shape(),
            mem_obj.get_dtype(),
            mem_obj.meta.fmt,
            eviction=False,
            busy_loop=True,
        )
        if buf_obj is None or buf_obj.tensor is None:
            logger.error("Failed to allocate PDBackend buffer for KV transfer")
            for already in rebased_objs:
                already.ref_count_down()
            return
        buf_obj.tensor.copy_(mem_obj.tensor)
        rebased_objs.append(buf_obj)

    try:
        import time
        receiver_init_port = transfer_spec.receiver_init_port[self.tp_rank]
        receiver_id = transfer_spec.receiver_host + str(receiver_init_port)
        key_strs = [k.to_string() for k in keys]
        logger.info(
            f"[PDBackend] P-side starting P2P KV transfer via MooncakeChannel. "
            f"Receiver ID: {receiver_id}, Num chunks: {len(keys)}. Keys: {key_strs}"
        )
        t_start = time.perf_counter()

        res = _original_batched_submit_put_task(
            self, keys, rebased_objs, transfer_spec, on_complete_callback
        )

        logger.info(
            f"[PDBackend] P-side successfully completed P2P KV transfer to {receiver_id}. "
            f"Num chunks: {len(keys)}. Cost: {(time.perf_counter() - t_start) * 1000:.2f} ms"
        )
        return res
    finally:
        for mo in rebased_objs:
            mo.ref_count_down()

PDBackend.batched_submit_put_task = _patched_batched_submit_put_task

# -------------------------------------------------------------------------
# PDBackend.__init__ (rebased on LMCache 0.5.6: nixl worker thread,
# corrected_device, config, cache_query_sockets, full_chunk_size_bytes;
# keeps local extras: TP port auto-expansion, mooncake_local_ip)
# -------------------------------------------------------------------------
def _patched_pd_backend_init(
    self,
    config: LMCacheEngineConfig,
    metadata: LMCacheMetadata,
):
    import queue as queue_mod

    from lmcache.v1.rpc_utils import get_zmq_context
    from lmcache.v1.storage_backend.pd_backend import PDConfig

    self.running = True
    self.tp_rank = metadata.worker_id
    self.config = config

    # Auto-generate port lists for TP ranks if only a base port is provided
    if config.pd_peer_init_port and len(config.pd_peer_init_port) == 1:
        base_port = config.pd_peer_init_port[0]
        config.pd_peer_init_port = [base_port + i for i in range(metadata.world_size)]
    if config.pd_peer_alloc_port and len(config.pd_peer_alloc_port) == 1:
        base_port = config.pd_peer_alloc_port[0]
        config.pd_peer_alloc_port = [base_port + i for i in range(metadata.world_size)]

    self.pd_config = PDConfig.from_cache_engine_config(
        config, metadata, self.tp_rank
    )

    self.corrected_device = get_correct_device(
        config.pd_buffer_device,
        metadata.worker_id,
    )

    # NOTE: sender/prefiller will not use this pool; only receiver/decoder will.
    self.data = {}
    self.data_lock = threading.Lock()

    # Async transfer support (LMCache 0.5.6): dedicated NIXL worker thread.
    self._nixl_queue: queue_mod.Queue = queue_mod.Queue()
    self._nixl_thread: threading.Thread | None = None
    self._nixl_agent_lock = threading.Lock()

    # Patched initialize_allocator is called here
    self.memory_allocator = self.initialize_allocator(config, metadata)
    assert isinstance(self.memory_allocator, PagedCpuGpuMemoryAllocator)

    self.zmq_context = get_zmq_context(use_asyncio=False)
    self.running_threads = []
    self.side_channels = []

    # Initialize transfer channel. Only the receiver binds a listener on
    # peer_init_url; the sender connects lazily.
    peer_init_url = None
    self.local_id = ""
    if (
        self.pd_config.peer_init_port is not None
        and self.pd_config.role == "receiver"
    ):
        peer_init_url = (
            f"{self.pd_config.peer_host}:{self.pd_config.peer_init_port}"
        )
        self.local_id = self.pd_config.peer_host + str(
            self.pd_config.peer_init_port
        )

    allocator = (
        self.memory_allocator.cpu_allocator
        if self.corrected_device == "cpu"
        else self.memory_allocator.gpu_allocator
    )

    mooncake_local_ip = config.get_extra_config_value("mooncake_local_ip", None)

    self.transfer_channel = transfer_channel_module.CreateTransferChannel(
        async_mode=False,
        channel_type=config.transfer_channel,
        role=self.pd_config.role,
        buffer_ptr=allocator.buffer_ptr,
        buffer_size=allocator.buffer_size,
        align_bytes=allocator.align_bytes,
        tp_rank=self.tp_rank,
        peer_init_url=peer_init_url,
        backends=config.nixl_backends,
        device=self.corrected_device,
        mooncake_local_ip=mooncake_local_ip,
    )
    self._nixl_backends = config.nixl_backends or ["UCX"]

    # Start the NIXL worker thread now that transfer_channel is ready
    self._nixl_thread = threading.Thread(
        target=self._nixl_worker_loop,
        name=f"nixl-worker-tp{metadata.worker_id}",
        daemon=True,
    )
    self._nixl_thread.start()
    self.running_threads.append(self._nixl_thread)

    # Shared state for sender and "both" roles
    self.initialized_peers = set()
    self.mem_alloc_sockets = {}
    self.cache_query_sockets = {}

    if self.pd_config.role == "sender":
        self._init_sender()
    elif self.pd_config.role == "receiver":
        self._init_receiver()
    elif self.pd_config.role == "both":
        self._init_sender()
    else:
        raise ValueError("Invalid PD role.")

    self.full_chunk_size_bytes = config.chunk_size

PDBackend.__init__ = _patched_pd_backend_init

# -------------------------------------------------------------------------
# PDBackend.get_blocking
# Add explicit logging to show D side receiving data
# -------------------------------------------------------------------------
_original_get_blocking = PDBackend.get_blocking

def _patched_get_blocking(self, key):
    mem_obj = _original_get_blocking(self, key)
    if mem_obj is not None:
        logger.info(f"[MooncakeChannel] Receiver (D-side) successfully accessed P-side KV Cache from Pinned Memory (Key: {key.chunk_hash})")
    return mem_obj

PDBackend.get_blocking = _patched_get_blocking

# NOTE: the old "bypass remote_url assertion" validate patch was deleted —
# LMCache 0.5.6 removed that upstream assertion, so the bypass is unnecessary.

# -------------------------------------------------------------------------
# Restrict StorageManager.remove to PDBackend
# -------------------------------------------------------------------------
_original_storage_manager_remove = StorageManager.remove

def _patched_storage_manager_remove(self, key, locations=None):
    """
    By default, LMCache's retrieve() calls remove(key) without specifying locations,
    which deletes the KV cache from ALL backends including Mooncake.
    This patch forces the default remove operation to ONLY target PDBackend.
    """
    if locations is None:
        locations = ["PDBackend"]
    return _original_storage_manager_remove(self, key, locations=locations)

StorageManager.remove = _patched_storage_manager_remove
logger.info("Monkey patched StorageManager.remove to only target PDBackend by default.")

# NOTE: the old TokenDatabase._hash_tokens patch was deleted — LMCache 0.5.6
# upstream already normalizes bytes hashes to int (_normalize_hash_to_int).

# NOTE: the old CacheEngineKey.to_string patch was deleted — LMCache 0.5.6
# upstream handles bytes chunk_hash via the chunk_hash_hex property.


# -------------------------------------------------------------------------
# Monkey patch NaiveSerializer.serialize to avoid background invalidation
# -------------------------------------------------------------------------
try:
    from lmcache.v1.storage_backend.naive_serde.naive_serde import NaiveSerializer
    from lmcache.v1.memory_management import TensorMemoryObj, MemoryObjMetadata

    _original_naive_serialize = NaiveSerializer.serialize

    class _DetachedTensorMemoryObj(TensorMemoryObj):
        def ref_count_down(self):
            with self.lock:
                if self.meta.ref_count > 0:
                    self.meta.ref_count -= 1

    def _patched_naive_serialize(self, memory_obj):
        if isinstance(memory_obj, TensorMemoryObj):
            new_meta = MemoryObjMetadata(
                shape=memory_obj.metadata.shape,
                dtype=memory_obj.metadata.dtype,
                address=memory_obj.metadata.address,
                phy_size=memory_obj.metadata.phy_size,
                ref_count=1,
                fmt=memory_obj.metadata.fmt,
            )
            return _DetachedTensorMemoryObj(
                raw_data=memory_obj.raw_data,
                metadata=new_meta,
                parent_allocator=None,
            )
        return _original_naive_serialize(self, memory_obj)

    NaiveSerializer.serialize = _patched_naive_serialize
    logger.info("Monkey patched NaiveSerializer.serialize to return a detached shallow copy")
except Exception as e:
    logger.warning(f"Failed to patch NaiveSerializer: {e}")


# -------------------------------------------------------------------------
# MooncakestoreConnector storage logs
# -------------------------------------------------------------------------
try:
    from lmcache.v1.storage_backend.connector.mooncakestore_connector import MooncakestoreConnector
    import time

    _original_mooncakestore_put = MooncakestoreConnector.put
    _original_mooncakestore_batched_put = MooncakestoreConnector.batched_put

    async def _patched_mooncakestore_put(self, key, memory_obj):
        logger.info(f"[Mooncakestore] P-side starting to store key: {key.to_string()} to Mooncake store.")
        t_start = time.perf_counter()
        await _original_mooncakestore_put(self, key, memory_obj)
        logger.info(
            f"[Mooncakestore] P-side successfully stored key: {key.to_string()} to Mooncake store. "
            f"Cost: {(time.perf_counter() - t_start) * 1000:.2f} ms"
        )

    async def _patched_mooncakestore_batched_put(self, keys, memory_objs):
        key_strs = [k.to_string() for k in keys]
        logger.info(f"[Mooncakestore] P-side starting to batch store {len(keys)} keys to Mooncake store. Keys: {key_strs}")
        t_start = time.perf_counter()
        await _original_mooncakestore_batched_put(self, keys, memory_objs)
        logger.info(
            f"[Mooncakestore] P-side successfully batch stored {len(keys)} keys to Mooncake store. "
            f"Cost: {(time.perf_counter() - t_start) * 1000:.2f} ms"
        )

    MooncakestoreConnector.put = _patched_mooncakestore_put
    MooncakestoreConnector.batched_put = _patched_mooncakestore_batched_put
    logger.info("Monkey patched MooncakestoreConnector put/batched_put to add storage logs.")
except Exception as e:
    logger.warning(f"Failed to patch MooncakestoreConnector logs: {e}")


# -------------------------------------------------------------------------
# PDBackend request-counted mailbox semantics for D-side pushed KV
# NOTE: the old _allocate_and_put replacement was deleted — LMCache 0.5.6
# upstream already implements the duplicate-key ref_count_up via
# contains(key, pin=True). remove()/drop_stale_keys() below are kept.
# -------------------------------------------------------------------------
try:
    def _patched_pd_backend_remove(self, key, force=True):
        # Normal retrieve path calls StorageManager.remove(key) before
        # CacheEngine.retrieve() releases the returned MemoryObj. For PDBackend
        # mailbox objects, that later ref_count_down() is the request release.
        # Therefore remove() only detaches the key when this retrieve is about
        # to consume the final outstanding pushed ref; it must not ref_count_down
        # itself or the retrieve path would double-release.
        with self.data_lock:
            mem_obj = self.data.get(key, None)
            if mem_obj is not None and mem_obj.get_ref_count() == 1:
                self.data.pop(key, None)
        if mem_obj is None:
            return False
        return True

    def _drop_stale_keys(self, keys):
        # Cleanup-only path covers decode requests whose pushed KV is fully
        # absorbed by vLLM PrefixBuffer. There is no normal retrieve, so this
        # method releases exactly one pushed-request ref for each key. The
        # physical object is removed only when that was the final outstanding
        # pushed ref.
        num_released = 0
        for key in keys:
            with self.data_lock:
                mem_obj = self.data.get(key, None)
                if mem_obj is not None and mem_obj.get_ref_count() == 1:
                    self.data.pop(key, None)
            if mem_obj is None:
                continue
            mem_obj.ref_count_down()
            num_released += 1
        return num_released

    PDBackend.remove = _patched_pd_backend_remove
    PDBackend.drop_stale_keys = _drop_stale_keys
    logger.info("Monkey patched PDBackend D-side request-refcounted mailbox semantics.")
except Exception as e:
    logger.warning(f"Failed to patch PDBackend D-side mailbox semantics: {e}")


# -------------------------------------------------------------------------
# MooncakestoreConnector get logs (D-side retrieve trace)
# Promotes _batch_get_into debug logs to info and adds per-batch summary.
# Enabled by LMCACHE_PD_VERIFY=1 (summary always prints; per-key detail
# only when verify is on, to avoid overhead in production).
# -------------------------------------------------------------------------
try:
    from lmcache.v1.storage_backend.connector.mooncakestore_connector import (
        MooncakestoreConnector,
    )
    import os

    _original_batch_get_into = MooncakestoreConnector._batch_get_into

    async def _patched_batch_get_into(self, keys):
        key_strs = [k.to_string() for k in keys]
        logger.info(
            "[PD-VERIFY-D-GET] batch_get_into start keys=%d key_samples=%s",
            len(key_strs), key_strs[:3],
        )
        # [COMPACT-Cache] 必须先 resize：mooncake C 层要求 buffer_size 与
        # 远端对象严格等大——P 写入拼接对象（row_bytes/token），D 分配必须
        # 同为 row_bytes/token，否则 C 读报 -600。resize 后首次注册 -600 为
        # 良性（本地拷贝路径不依赖注册）。
        _pd_resize_mooncake_connector(self)
        t_start = time.perf_counter()
        results = await _original_batch_get_into(self, keys)
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        hit = sum(1 for r in results if r is not None)
        logger.info(
            "[PD-VERIFY-D-GET] batch_get_into end keys=%d hit=%d "
            "elapsed_ms=%.3f",
            len(keys), hit, elapsed_ms,
        )
        # [COMPACT-Cache] get 边界原样返回，仅记录有效字节数；
        # 拼接组装与写卡由下游的拼接分支完成
        return _pd_unpack_results(self, results)

    if not hasattr(MooncakestoreConnector, "_PD_ORIG_INIT"):
        MooncakestoreConnector._PD_ORIG_INIT = MooncakestoreConnector.__init__

        def _pd_init(self, *a, **kw):
            MooncakestoreConnector._PD_ORIG_INIT(self, *a, **kw)
            _PD_MOONCAKE_INSTANCES.append(self)

        MooncakestoreConnector.__init__ = _pd_init

    MooncakestoreConnector._batch_get_into = _patched_batch_get_into
    logger.info(
        "Monkey patched MooncakestoreConnector._batch_get_into to add get logs."
    )

    if not hasattr(MooncakestoreConnector, "_PD_ORIG_INIT"):
        MooncakestoreConnector._PD_ORIG_INIT = MooncakestoreConnector.__init__

        def _pd_init(self, *a, **kw):
            MooncakestoreConnector._PD_ORIG_INIT(self, *a, **kw)
            _PD_MOONCAKE_INSTANCES.append(self)

        MooncakestoreConnector.__init__ = _pd_init

    MooncakestoreConnector._batch_get_into = _patched_batch_get_into
    logger.info(
        "Monkey patched MooncakestoreConnector._batch_get_into to add get logs."
    )


    def _pd_reshape_partial_chunk(self, memory_obj, bytes_read):
        # 每个对象的字节数必须是拼接行宽的整数倍（对象 =
        # T×row，含尾 chunk）。不满足即为损坏数据或外来对象——显式报错
        # 快速失败，绝不按其它布局解读（那会产出静默错数据）。
        row = _pd_row_bytes()
        if row <= 0:
            raise RuntimeError(
                "compact 传输 row not derived (kv_caches not registered?)")
        if bytes_read <= 0 or bytes_read % row != 0:
            raise RuntimeError(
                f"non-compact object rejected: bytes_read={bytes_read} "
                f"is not a multiple of compact row {row}")
        self._pd_last_compact_read = bytes_read
        return memory_obj

    MooncakestoreConnector.reshape_partial_chunk = _pd_reshape_partial_chunk
    logger.info(
        "[COMPACT-Cache] reshape_partial_chunk passthrough installed"
    )
except Exception as e:
    logger.warning(f"Failed to patch MooncakestoreConnector get logs: {e}")


# -------------------------------------------------------------------------
# D-side real kv_caches layout probe
# LMCache 0.5.6 builds metadata.kv_shape from the model config's theoretical
# head_size (lmcache/integration/vllm/utils.py), while the tensors actually
# registered by vLLM can be wider. Probe the real layout at registration time
# so the two sides can be compared entry by entry.
# -------------------------------------------------------------------------
try:
    from lmcache.integration.vllm.lmcache_connector_v1 import (
        LMCacheConnectorV1Dynamic,
    )

    _original_register_kv_caches = LMCacheConnectorV1Dynamic.register_kv_caches

    def _patched_register_kv_caches(self, kv_caches):
        try:
            items = list(kv_caches.items())
            detail = [
                (k, tuple(v.shape), v.numel() * v.element_size())
                for k, v in items[:4]
            ]
            bytes_list = [v.numel() * v.element_size() for _, v in items]
            def _find_metadata(obj):
                seen = 0
                while obj is not None and seen < 6:
                    md = getattr(obj, "metadata", None)
                    if md is not None and getattr(md, "kv_shape", None):
                        return md
                    for attr in ("_lmcache_engine", "engine", "_manager", "_parent"):
                        nxt = getattr(obj, attr, None)
                        if nxt is not None and nxt is not obj:
                            found = _find_metadata(nxt) if seen < 5 else None
                            if found is not None:
                                return found
                    break
                return None

            _meta_obj = _find_metadata(self)
            md_shape = getattr(_meta_obj, "kv_shape", None)
            from collections import Counter as _Cnt

            def _suffix(k):
                if "indexer" in k:
                    return "indexer.k_cache"
                if k.endswith("attn"):
                    return "attn"
                return "other"

            groups = _Cnt()
            for k, v in items:
                groups[(_suffix(k), tuple(v.shape))] += 1

            # ordered, run-length-encoded key order (which slot index holds
            # indexer vs MLA) — needed to map the assembled 156-slot tensor
            # back onto vLLM's real kv_caches tensors.
            order = []
            for k, _ in items:
                sfx = _suffix(k)
                if not order or order[-1][0] != sfx:
                    order.append([sfx, 1])
                else:
                    order[-1][1] += 1
            logger.info(
                "[PD-DEBUG] D-side kv_caches ORDER (rle): %s", order,
            )
            logger.info(
                "[PD-DEBUG] D-side real kv_caches: n=%d total_bytes=%d "
                "groups=%s metadata.kv_shape=%s",
                len(items), sum(bytes_list), dict(groups), md_shape,
            )

            # LMCache 0.5.6 builds metadata.kv_shape from the model config's
            # theoretical head_size (lmcache/integration/vllm/utils.py), but
            # GLM-5's uint8 MLA cache is a packed layout: the real per-token
            # width is 656 (512 fp8 + 64*2 bf16 rope + 4*4 fp32 scale), while
            # the theoretical value is 576. Loading with 576 makes the
            # transfer reinterpret the buffer with the wrong stride, so the
            # retrieved KV is shifted and the decode output is garbage.
            # Use the actually registered MLA plane width instead.
            meta = _meta_obj
            if meta is not None and getattr(meta, "kv_shape", None):
                mla_w = None
                for k, v in items:
                    if "indexer" in k:
                        continue
                    if hasattr(v, "shape") and len(v.shape) >= 3:
                        mla_w = int(v.shape[-1])
                        break
                cur = tuple(meta.kv_shape)
                # slot 数 = 实际注册的 kv_caches 条目数（MLA + DSA indexer），
                # 旧栈也是把 indexer 层计入 num_layer；0.5.6 只算 model 层，
                # 会让 chunk 字节数与 P 侧不一致。
                n_slots = len(items)
                new_shape = list(cur)
                if mla_w:
                    new_shape[4] = mla_w
                if n_slots:
                    new_shape[0] = n_slots
                # dim 拼接布局：D 侧对象形状须与P 侧一致
                # [1,1,T,row_bytes]，否则 _batch_get_into 按 [kv,层数,T,656] 分配
                # 接收缓冲
                # 截断 mooncake 数据。row 由 _pd_row_bytes 从层宽 +
                # manifest stage 层数推导（P 侧按统一满行写）。
                _PD_LAYER_WIDTHS[:] = [
                    int(v.shape[-1]) for k, v in items
                ]
                _PD_BLOCK_SIZE = int(
                    next(v.shape[1] for k, v in items
                         if int(v.shape[-1]) >= _COMPACT_MODEL_MIN_WIDTH))
                row = _pd_row_bytes()
                new_shape = [1, 1, cur[2], 1, row]
                logger.info(
                    "[COMPACT-Cache] layer widths 记录ed: %s bs=%d",
                    _PD_LAYER_WIDTHS, _PD_BLOCK_SIZE,
                )
                # connector 的 meta_shapes/full/single 在构造期按每层 656 的
                # 布局快照（彼时 kv_caches 尚未注册、只有配置信息），mooncake get
                # 的 buffer 尺寸必须与 P 写入的拼接对象一致，否则 C 层尺寸
                # 不匹配直接失败
                chunk_size = int(cur[2])
                for inst in _PD_MOONCAKE_INSTANCES:
                    inst.meta_shapes = [torch.Size(
                        [1, 1, chunk_size, row])]
                    inst.full_chunk_size_bytes = chunk_size * row
                    inst.single_token_size = row
                logger.info(
                    "[COMPACT-Cache] %d mooncake connector(s) resized "
                    "to compact (%d B/token, chunk=%d)",
                    len(_PD_MOONCAKE_INSTANCES), row, chunk_size,
                )
                if tuple(new_shape) != cur:
                    try:
                        meta.kv_shape = tuple(new_shape)
                    except Exception:
                        object.__setattr__(meta, "kv_shape", tuple(new_shape))
                    logger.info(
                        "[PD-DEBUG] fixed metadata.kv_shape %s -> %s "
                        "(real slot count / MLA plane width)",
                        cur, tuple(new_shape),
                    )
        except Exception as e:
            logger.warning("[PD-DEBUG] kv_caches layout probe failed: %s", e)
        return _original_register_kv_caches(self, kv_caches)

    LMCacheConnectorV1Dynamic.register_kv_caches = _patched_register_kv_caches
    logger.info("Monkey patched LMCacheConnectorV1Dynamic.register_kv_caches for layout probe.")
except Exception as e:
    logger.warning("Failed to patch register_kv_caches layout probe: %s", e)


# ===== [COMPACT-Cache] dim 拼接布局全链路（尺寸从层宽 tensor 推导）=====
# P 侧（LMCache-TPU）产出 [1, 1, T, row_bytes] uint8 对象：每 token 行 =
# KVCache 行(656)与 IndexerCache 行(132)沿 dim(-1) 按层序直接拼接，
# indexer 行内 [128,132) 自带 fp32 scale。D 侧两处瞬态拷贝均按拼接
# 字节数执行：
#   - get 边界（_pd_unpack_results）零拷贝原样返回，仅 记录有效字节数；
#   - assemble_two_stages 拼接分支：各 stage 内容段一次 cat，层位置映射记录在 obj 上；
#   - dsa_aware_to_gpu 拼接分支：单次 H2D + 逐层写入各层缓存。
# 各层行宽表由 _patched_register_kv_caches 在注册 kv_caches 时保存
# （每 token 字节数）。

_COMPACT_MODEL_MIN_WIDTH = 512


def _pd_stage_layer_counts():
    """每 stage 的层数（model 数 = indexer 数），从 manifest 推导；
    PP<=1 / manifest 未建时返回 None。"""
    from lmcache_gpu.v1.pp_hetero.manifest import get_manifest
    m = get_manifest()
    if m is None or m.pp_stage_count <= 1:
        return None
    return [m.layers_of(s) for s in range(m.pp_stage_count)]


def _pd_row_bytes():
    """P 侧 传输行宽：PP>1 为单 stage 行宽 = (model_w+idx_w)×max_stage 层
    （stage0/3 内容不满也按满行写）；单 stage 为全层行宽。"""
    if not _PD_LAYER_WIDTHS:
        return 0
    idx_ws = [w for w in _PD_LAYER_WIDTHS if w < _COMPACT_MODEL_MIN_WIDTH]
    model_ws = [w for w in _PD_LAYER_WIDTHS if w >= _COMPACT_MODEL_MIN_WIDTH]
    if not model_ws or not idx_ws:
        return 0
    counts = _pd_stage_layer_counts()
    pairs = max(counts) if counts else len(_PD_LAYER_WIDTHS) // 2
    return (max(model_ws) + max(idx_ws)) * pairs




# ===== [COMPACT-Cache] get 边界原样返回：拼接 obj 原样返回 =====
# D 侧真正的 GPU 写入路径是 lmcache_gpu_connector_v1.dsa_aware_to_gpu（模块级
# 替换了 V2.to_gpu）。解包/组装下沉到 assemble_two_stages 与 dsa_aware_to_gpu
# 的拼接分支后，get 边界只负责 记录有效字节数（mooncake 分配缓冲按
# 构造期理论尺寸分配，可能大于 bytes_read）。

_PD_LAYER_WIDTHS: list = []
_PD_MOONCAKE_INSTANCES: list = []
_PD_BLOCK_SIZE: int = 0
_PD_DIAG = {"left": 30}


def _pd_get_raw(obj):
    """mooncake connector 分配的 obj 暴露 raw_tensor（.tensor 属性对其为
    None）；CPU 分页池（MixedMemoryAllocator）按多组形状分配时 raw_tensor
    是 tuple（每组一个 tensor）——mooncake 从 data_ptr 起连续写入跨组内存，
    flatten 成单张量恢复真实字节序。"""
    t = getattr(obj, "raw_tensor", None)
    if t is None:
        t = getattr(obj, "tensor", None)
    if isinstance(t, (tuple, list)):
        t = torch.cat([x.reshape(-1) for x in t if x is not None])
    return t


def _pd_total_bytes(obj):
    """obj 原始缓冲总字节数（多组 tuple 不做 cat，仅求和）。"""
    t = getattr(obj, "raw_tensor", None)
    if t is None:
        t = getattr(obj, "tensor", None)
    if t is None:
        return 0
    if isinstance(t, (tuple, list)):
        return sum(x.numel() for x in t if x is not None)
    return t.numel()


def _pd_resize_mooncake_connector(conn):
    """首次 get 前把 connector 的分配尺寸改写为拼接尺寸（构造期只有配置信息、
    按每层 656 的布局快照，mooncake 对象是拼接尺寸——C 层要求两者严格
    相等，不匹配会直接失败）。"""
    if conn is None or getattr(conn, "_pd_resized", False):
        return
    if not _PD_LAYER_WIDTHS:
        return
    row = _pd_row_bytes()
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


def _pd_unpack_results(self, results):
    """get 边界原样返回：拼接 obj 原样返回（零拷贝），仅 记录有效字节数。

    解包/组装下沉到 assemble_two_stages（拼接 cat）与 dsa_aware_to_gpu
    （拼接 H2D + scatter），此处不再构造宽 obj、不做 ref 换手。obj 上
    的 _pd_compact_bytes 供 d_assembler 识别有效拼接字节数（mooncake
    分配缓冲按构造期理论尺寸分配，可能大于 bytes_read）。"""
    br = int(getattr(self, "_pd_last_compact_read", 0) or 0)
    row = _pd_row_bytes()
    if not (br > 0 and row > 0 and br % row == 0):
        br = 0
    for r in results:
        if r is None:
            continue
        val = br if (br and _pd_total_bytes(r) >= br) else 0
        try:
            r._pd_compact_bytes = val
        except AttributeError:
            pass
    self._pd_last_compact_read = 0
    if _PD_DIAG["left"] > 0:
        _PD_DIAG["left"] -= 1
        logger.info(
            "[COMPACT-Cache][PASS] bytes_read=%d row=%d results=%d",
            br, row, len(results),
        )
    return results


# -------------------------------------------------------------------------
#  FSConnector读数据并作格式处理（D 侧解耦推理）
#
# KV cache 在硬盘/远端里存的是紧凑格式——每个 token 一行数据(15760B）。
# FSConnector将数据读到内存后，按这个格式
# 截掉内存分配多余部分。
# -------------------------------------------------------------------------
try:
    from lmcache.v1.storage_backend.connector.fs_connector import FSConnector

    if not getattr(FSConnector, "_PD_COMPACT_GET_PATCHED", False):
        FSConnector._PD_ORIG_GET = FSConnector.get

        async def _pd_fs_get(self, key):
            row = _pd_row_bytes()
            if row > 0:
                self._pd_last_compact_read = row
            obj = await FSConnector._PD_ORIG_GET(self, key)
            self._pd_last_compact_read = 0
            if obj is None:
                return obj
            shape = getattr(getattr(obj, "meta", None), "shape", None)
            if (row > 0 and shape is not None and len(shape) == 4
                    and shape[0] == 1 and shape[1] == 1
                    and shape[3] == row):
                try:
                    obj._pd_compact_bytes = shape[2] * row
                except AttributeError:
                    pass
            return obj

        FSConnector.get = _pd_fs_get
        FSConnector._PD_COMPACT_GET_PATCHED = True
        logger.info(
            "[PD-COMPACT-788] FSConnector.get get-boundary passthrough installed"
        )
except ImportError:
    logger.info("[PD-COMPACT-788] FSConnector unavailable; fs unpack skipped")
