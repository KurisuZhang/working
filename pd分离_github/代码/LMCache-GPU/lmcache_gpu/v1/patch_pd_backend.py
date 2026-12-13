# SPDX-License-Identifier: Apache-2.0

import asyncio
import queue
from collections import Counter
import threading
import time
import torch
import zmq
from lmcache.logging import init_logger
from lmcache.v1.metadata import LMCacheMetadata
from lmcache.v1.config import LMCacheEngineConfig
from lmcache.v1.memory_management import (
    MemoryFormat, MemoryObjMetadata, TensorMemoryObj,
)
from lmcache.v1.rpc_utils import get_zmq_context
from lmcache.v1.storage_backend.pd_backend import PDConfig
from lmcache.v1.storage_backend.naive_serde.naive_serde import NaiveSerializer
from lmcache.v1.memory_allocators.paged_cpu_gpu_memory_allocator import (
    PagedCpuGpuMemoryAllocator,
)
from lmcache.v1.transfer_channel.transfer_utils import get_correct_device

import lmcache.v1.storage_backend.pd_backend as pd_backend_module
from lmcache.v1.storage_backend.pd_backend import PDBackend
import lmcache.v1.transfer_channel as transfer_channel_module
from lmcache.integration.vllm.utils import get_size_bytes
from lmcache.v1.storage_backend.storage_manager import StorageManager
from lmcache_gpu.v1.pp_hetero.compact_layout import get_compact_layout
from lmcache_gpu.v1.pp_hetero.manifest import get_manifest
from lmcache_gpu.v1.transfer_channel.mooncake_channel import MooncakeChannel

logger = init_logger(__name__)


# -------------------------------------------------------------------------
# CreateTransferChannel (to support "mooncake")
# -------------------------------------------------------------------------
_original_create_transfer_channel = transfer_channel_module.CreateTransferChannel

def _patched_create_transfer_channel(channel_type: str, *args, **kwargs):
    """Create the transfer channel, forcing MooncakeChannel for
    "mooncake".

    Inputs: channel_type (str) plus args/kwargs forwarded to the
    channel constructor. Output: a TransferChannel instance
    (MooncakeChannel for "mooncake", else the upstream channel)."""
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
    """Create the PDBackend paged buffer allocator with aligned sizes.

    Computes the full (TP-gathered) chunk shape, aligns
    config.pd_buffer_size down to whole chunks, and initializes a CPU
    pinned or GPU paged allocator (mooncake requires CPU).

    Inputs:
    - self: PDBackend.
    - config: LMCacheEngineConfig (pd_buffer_size / pd_buffer_device /
      transfer_channel).
    - metadata: LMCacheMetadata (kv_shape / kv_dtype / use_mla /
      world_size).

    Output: PagedCpuGpuMemoryAllocator; sets self.allocator_type to
    "cpu"/"gpu". Raises ValueError when the buffer is smaller than
    one chunk or mooncake is requested with a non-CPU device."""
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
        num_layers = manifest.layers_of(0)   # 单 stage 层数(假设两 stage 相等)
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

    # get_size_bytes / init_*_memory_allocator take shape/dtype lists.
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

PDBackend.initialize_allocator = _patched_initialize_allocator

# -------------------------------------------------------------------------
# PDBackend.batched_submit_put_task
# Fixes LMCache native bug where receiver crashes if store() is called
# -------------------------------------------------------------------------
_original_batched_submit_put_task = PDBackend.batched_submit_put_task

def _patched_batched_submit_put_task(
    self, keys, memory_objs, transfer_spec=None, on_complete_callback=None
):
    """Submit put (send) tasks; receivers ignore them.

    Inputs: self (PDBackend), keys (chunk keys), memory_objs (objects
    to send), transfer_spec, on_complete_callback. 
    Output: the upstream return value; no-op for the receiver role."""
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
# PDBackend.__init__ replacement: full upstream init semantics (nixl
# worker thread, corrected_device, config, cache_query_sockets,
# full_chunk_size_bytes) plus local extras (TP port auto-expansion,
# mooncake_local_ip)
# -------------------------------------------------------------------------
def _patched_pd_backend_init(
    self,
    config: LMCacheEngineConfig,
    metadata: LMCacheMetadata,
):
    """PDBackend.__init__ replacement.

    Runs the full upstream init (PDConfig, corrected_device, NIXL
    worker thread queue, allocator via the patched
    initialize_allocator) plus local extras: TP-rank port
    auto-expansion (base port + rank) and mooncake_local_ip handling.

    Inputs: self (PDBackend), config (LMCacheEngineConfig), metadata
    (LMCacheMetadata). 
    Output: None; 
    
    sets pd_config / data pool /
    memory_allocator and friends on self."""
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

    # Async transfer support: dedicated NIXL worker thread.
    self._nixl_queue: queue.Queue = queue.Queue()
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
    """get_blocking wrapper logging receiver-side hits.

    Input: self (PDBackend), key (CacheEngineKey). 
    Output: the upstream MemoryObj (or None); 
    
    logs when the D side pulls P-side
    KV from pinned memory."""
    mem_obj = _original_get_blocking(self, key)
    if mem_obj is not None:
        logger.info(f"[MooncakeChannel] Receiver (D-side) successfully accessed P-side KV Cache from Pinned Memory (Key: {key.chunk_hash})")
    return mem_obj

PDBackend.get_blocking = _patched_get_blocking

# -------------------------------------------------------------------------
# Restrict StorageManager.remove to PDBackend
# -------------------------------------------------------------------------
_original_storage_manager_remove = StorageManager.remove

def _patched_storage_manager_remove(self, key, locations=None):
    """Restrict the default StorageManager.remove to PDBackend only.

    retrieve() calls remove(key) without locations, which would
    delete the KV from ALL backends including Mooncake; this patch
    forces the default to target PDBackend only.

    Inputs: self (StorageManager), key (CacheEngineKey), locations
    (None -> ["PDBackend"]). 
    Output: the upstream remove return
    value."""
    if locations is None:
        locations = ["PDBackend"]
    return _original_storage_manager_remove(self, key, locations=locations)

StorageManager.remove = _patched_storage_manager_remove
logger.info("Monkey patched StorageManager.remove to only target PDBackend by default.")

# -------------------------------------------------------------------------
# Monkey patch NaiveSerializer.serialize to avoid background invalidation
# -------------------------------------------------------------------------
try:
    _original_naive_serialize = NaiveSerializer.serialize

    class _DetachedTensorMemoryObj(TensorMemoryObj):
        def ref_count_down(self):
            """Decrement the ref count, floor at 0.

            Input: self. Output: None (mutates meta.ref_count).
            Detached copies must not release the shared buffer on
            over-release."""
            with self.lock:
                if self.meta.ref_count > 0:
                    self.meta.ref_count -= 1

    def _patched_naive_serialize(self, memory_obj):
        """Return a detached shallow copy of TensorMemoryObj inputs.

        The copy shares raw_data but owns a fresh ref-count-1
        metadata, so the sender's later ref_count_down() cannot
        free the buffer while the transfer still reads it.

        Input: memory_obj (MemoryObj). Output: the detached copy for
        TensorMemoryObj inputs, else the upstream serializer's
        return value."""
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

    _original_mooncakestore_put = MooncakestoreConnector.put
    _original_mooncakestore_batched_put = MooncakestoreConnector.batched_put

    async def _patched_mooncakestore_put(self, key, memory_obj):
        """put wrapper logging per-key store cost in ms.

        Inputs: self (MooncakestoreConnector), key (CacheEngineKey),
        memory_obj. Output: the upstream put return value."""
        logger.info(f"[Mooncakestore] P-side starting to store key: {key.to_string()} to Mooncake store.")
        t_start = time.perf_counter()
        await _original_mooncakestore_put(self, key, memory_obj)
        logger.info(
            f"[Mooncakestore] P-side successfully stored key: {key.to_string()} to Mooncake store. "
            f"Cost: {(time.perf_counter() - t_start) * 1000:.2f} ms"
        )

    async def _patched_mooncakestore_batched_put(self, keys, memory_objs):
        """batched_put wrapper logging the batch store cost in ms.

        Inputs: self, keys (list[CacheEngineKey]), memory_objs.
        Output: the upstream batched_put return value."""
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
# -------------------------------------------------------------------------
try:
    def _patched_pd_backend_remove(self, key, force=True):
        """Detach a mailbox key on its final outstanding request ref.

        The normal retrieve path calls remove(key) before
        CacheEngine.retrieve() releases the returned MemoryObj; that
        later ref_count_down() is the request release. remove()
        therefore only detaches the key when this retrieve is about
        to consume the final outstanding pushed ref -- it must not
        ref_count_down itself or the retrieve would double-release.

        Input: self (PDBackend), key. Output: True when the key was
        present, else False."""
        with self.data_lock:
            mem_obj = self.data.get(key, None)
            if mem_obj is not None and mem_obj.get_ref_count() == 1:
                self.data.pop(key, None)
        if mem_obj is None:
            return False
        return True

    def _drop_stale_keys(self, keys):
        """Release one pushed-request ref per key (cleanup-only path).

        Covers decode requests whose pushed KV is fully absorbed by
        the vLLM PrefixBuffer: there is no normal retrieve, so this
        releases exactly one pushed-request ref per key; the
        physical object is removed only when that was the final
        outstanding ref.

        Input: self (PDBackend), keys (list of CacheEngineKey).
        Output: int, the number of refs released."""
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
        """_batch_get_into wrapper: resize to compact sizes, log the
        batch, record valid byte counts on the returned objects.

        Resizes this connector's allocation sizes to the compact
        wire sizes before the first get (the C layer requires the
        local buffer to equal the remote object size), then logs the
        batch get span/hit count and delegates the results to
        layout.unpack_results, which stamps _pd_compact_bytes on each
        object for the assembler.

        Input: self (MooncakestoreConnector), keys
        (list[CacheEngineKey]). Output: the upstream results list
        (objects annotated with _pd_compact_bytes)."""
        key_strs = [k.to_string() for k in keys]
        logger.info(
            "[PD-VERIFY-D-GET] batch_get_into start keys=%d key_samples=%s",
            len(key_strs), key_strs[:3],
        )
        # [COMPACT-Cache] 必须先 resize: mooncake C 层要求 buffer_size 与
        # 远端对象严格等大--P 写入拼接对象(row_bytes/token), D 分配必须
        # 同为 row_bytes/token, 否则 C 读报 -600.resize 后首次注册 -600 为
        # 良性(本地拷贝路径不依赖注册).
        get_compact_layout().resize_mooncake_connector(self)
        t_start = time.perf_counter()
        results = await _original_batch_get_into(self, keys)
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        hit = sum(1 for r in results if r is not None)
        logger.info(
            "[PD-VERIFY-D-GET] batch_get_into end keys=%d hit=%d "
            "elapsed_ms=%.3f",
            len(keys), hit, elapsed_ms,
        )
        # [COMPACT-Cache] get 边界原样返回, 仅记录有效字节数;
        # 拼接组装与写卡由下游的拼接分支完成
        return get_compact_layout().unpack_results(self, results)

    if not hasattr(MooncakestoreConnector, "_PD_ORIG_INIT"):
        MooncakestoreConnector._PD_ORIG_INIT = MooncakestoreConnector.__init__

        def _pd_init(self, *a, **kw):
            """__init__ wrapper registering each instance into
            layout.mooncake_instances (for compact resize at first
            get)."""
            MooncakestoreConnector._PD_ORIG_INIT(self, *a, **kw)
            get_compact_layout().mooncake_instances.append(self)

        MooncakestoreConnector.__init__ = _pd_init

    MooncakestoreConnector._batch_get_into = _patched_batch_get_into
    logger.info(
        "Monkey patched MooncakestoreConnector._batch_get_into to add get logs."
    )


    def compact_reshape_passthrough(self, memory_obj, bytes_read):
        """compact 直通 reshape: 只记录原始字节数, 不做形状重排.

        每个对象的字节数必须是 compact 行宽的整数倍(对象 = token 数
        × 行宽, 尾 chunk 同样成立); 不满足即为损坏或异构数据, 立即
        报错拒绝, 绝不按其它布局重新解释(那会静默损坏数据). 字节数
        盖在对象自身(逐对象, 批安全: 多 key 的 batched_get 会让每个
        对象经过本函数, 连接器级的单一值会被逐对象覆盖, 把整批误标
        成最后一个对象的字节数), 同时暂存到
        self._pd_last_compact_read 供 layout.unpack_results 使用
        (单 key 兼容兜底).

        Inputs: self(MooncakestoreConnector/FSConnector),
        memory_obj, bytes_read(int). Output: memory_obj(盖
        _pd_compact_bytes 戳, 其余不变); 字节数不是行宽整数倍时
        raises RuntimeError."""
        row = get_compact_layout().row_bytes()
        if row <= 0:
            raise RuntimeError(
                "compact 传输 row not derived (kv_caches not registered?)")
        if bytes_read <= 0 or bytes_read % row != 0:
            raise RuntimeError(
                f"non-compact object rejected: bytes_read={bytes_read} "
                f"is not a multiple of compact row {row}")
        try:
            memory_obj._pd_compact_bytes = bytes_read
        except AttributeError:
            pass
        self._pd_last_compact_read = bytes_read
        return memory_obj

    MooncakestoreConnector.reshape_partial_chunk = compact_reshape_passthrough
    logger.info(
        "[COMPACT-Cache] reshape_partial_chunk passthrough installed"
    )

    # fs:// 后端(离线解耦交付)读到的是同一份 compact 布局字节(导出=
    # 纯搬运), 但 FSConnector 没有 mooncake 这里的直通补丁, 会落到
    # cache_engine 的 pp_aware 版本上: 该版本需要 compact row 快速
    # 分支或 CURRENT_GET_STAGE 提示, fs 读路径两者皆无, reshape 抛
    # "pp_stage hint is required" -> "Failed to read from file" ->
    # KV 加载失败, 请求全判死(2026-12-03 离线首测实测)。同一份直通
    # 补丁装到 FSConnector 上, fs 读路径与 mooncake 路径行为一致。
    from lmcache.v1.storage_backend.connector.fs_connector import FSConnector

    FSConnector.reshape_partial_chunk = compact_reshape_passthrough
    logger.info(
        "[COMPACT-Cache] FSConnector reshape_partial_chunk passthrough installed"
    )
except Exception as e:
    logger.warning(f"Failed to patch MooncakestoreConnector get logs: {e}")


# -------------------------------------------------------------------------
# D-side real kv_caches layout probe
# metadata.kv_shape is built from the model config's theoretical head_size
# (lmcache/integration/vllm/utils.py), while the tensors actually registered
# by vLLM can be wider. Probe the real layout at registration time so the
# two sides can be compared entry by entry.
# -------------------------------------------------------------------------
try:
    from lmcache.integration.vllm.lmcache_connector_v1 import (
        LMCacheConnectorV1Dynamic,
    )

    _original_register_kv_caches = LMCacheConnectorV1Dynamic.register_kv_caches

    def _patched_register_kv_caches(self, kv_caches):
        """register_kv_caches wrapper probing the real D-side layout.

        Records the per-layer widths and layer-name roles in
        registration order into the CompactLayout registry,
        derives the block size and the compact row width, fixes
        metadata.kv_shape (real slot count + real MLA plane width +
        compact row so the receive buffers match the P-side objects)
        and resizes the mooncake connectors to the compact sizes.

        Input: kv_caches (dict layer name -> paged tensor).
        Output: the upstream register_kv_caches return value."""
        try:
            items = list(kv_caches.items())
            detail = [
                (k, tuple(v.shape), v.numel() * v.element_size())
                for k, v in items[:4]
            ]
            bytes_list = [v.numel() * v.element_size() for _, v in items]
            def _find_metadata(obj):
                """Dig the LMCacheMetadata (with kv_shape) out of a
                connector/engine chain, max 6 hops.

                Input: obj. Output: the metadata object or None."""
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

            def _suffix(k):
                """Classify a layer name for debug grouping.

                Input: layer name k. Output: "indexer.k_cache" |
                "attn" | "other"."""
                if "indexer" in k:
                    return "indexer.k_cache"
                if k.endswith("attn"):
                    return "attn"
                return "other"

            groups = Counter()
            for k, v in items:
                groups[(_suffix(k), tuple(v.shape))] += 1

            # ordered, run-length-encoded key order (which slot index holds
            # indexer vs MLA) - needed to map the assembled 156-slot tensor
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

            # metadata.kv_shape is built from the model config's theoretical
            # head_size (lmcache/integration/vllm/utils.py), but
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
                # slot 数 = 实际注册的 kv_caches 条目数(MLA + DSA indexer).
                # metadata.kv_shape 只算 model 层, 会让 chunk 字节数与
                # P 侧不一致, 用实际条目数修正.
                n_slots = len(items)
                new_shape = list(cur)
                if mla_w:
                    new_shape[4] = mla_w
                if n_slots:
                    new_shape[0] = n_slots
                # dim 拼接布局: D 侧对象形状须与P 侧一致
                # [1,1,T,row_bytes], 否则 _batch_get_into 按 [kv,层数,T,656] 分配
                # 接收缓冲. 状态(层宽/角色/块大小)写入 layout 注册表,
                # row 由 row_bytes 从层宽 + manifest stage 层数推导
                # (P 侧按统一满行写).
                _layout = get_compact_layout()
                _layout.update_from_kv_caches(items)
                row = _layout.row_bytes()
                new_shape = [1, 1, cur[2], 1, row]
                logger.info(
                    "[COMPACT-Cache] layer widths recorded: %s bs=%d",
                    _layout.widths, _layout.block_size,
                )
                try:
                    _sw = _layout.indexer_scale_w()
                    logger.info(
                        "[COMPACT-Cache] indexer in-row split: k=%dB "
                        "scale=%dB (w - index_head_dim)",
                        max(
                            w for w, r in zip(_layout.widths, _layout.roles)
                            if r == "indexer") - _sw, _sw)
                except Exception as _e:
                    logger.warning(
                        "[COMPACT-Cache] indexer scale width derivation "
                        "failed: %s", _e)
                # connector 的 meta_shapes/full/single 在构造期按每层 656 的
                # 布局快照(彼时 kv_caches 尚未注册, 只有配置信息), mooncake get
                # 的 buffer 尺寸必须与 P 写入的拼接对象一致, 否则 C 层尺寸
                # 不匹配直接失败
                chunk_size = int(cur[2])
                for inst in _layout.mooncake_instances:
                    inst.meta_shapes = [torch.Size(
                        [1, 1, chunk_size, row])]
                    inst.full_chunk_size_bytes = chunk_size * row
                    inst.single_token_size = row
                logger.info(
                    "[COMPACT-Cache] %d mooncake connector(s) resized "
                    "to compact (%d B/token, chunk=%d)",
                    len(_layout.mooncake_instances), row, chunk_size,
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

# -------------------------------------------------------------------------
#  FSConnector读数据并作格式处理(D 侧解耦推理)
#
# KV cache 在硬盘/远端里存的是紧凑格式--每个 token 一行数据(15760B).
# FSConnector将数据读到内存后, 按这个格式
# 截掉内存分配多余部分.
# -------------------------------------------------------------------------
try:
    from lmcache.v1.storage_backend.connector.fs_connector import FSConnector

    if not getattr(FSConnector, "_PD_COMPACT_GET_PATCHED", False):
        FSConnector._PD_ORIG_GET = FSConnector.get

        async def _pd_fs_get(self, key):
            """FSConnector.get wrapper stamping compact byte counts.

            Reads the compact row width, fetches via the upstream
            get, then stamps _pd_compact_bytes = shape[2]*row on
            [1,1,T,row] objects (the size hint for the assembler).

            Input: self (FSConnector), key (CacheEngineKey).
            Output: the upstream MemoryObj (or None), annotated."""
            row = get_compact_layout().row_bytes()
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
            "[COMPACT-Cache] FSConnector.get get-boundary passthrough installed"
        )
except ImportError:
    logger.info("[COMPACT-Cache] FSConnector unavailable; fs unpack skipped")
