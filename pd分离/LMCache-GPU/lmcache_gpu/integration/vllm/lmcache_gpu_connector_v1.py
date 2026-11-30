# SPDX-License-Identifier: Apache-2.0

import os
import torch
import threading
import time
import msgpack
import zmq
from typing import Any

# Third Party
from vllm.config import VllmConfig
from vllm.distributed.kv_transfer.kv_connector.v1.base import KVConnectorRole
from vllm.logger import init_logger

# First Party
import lmcache_gpu  # noqa: F401 (This crucially triggers the cache_engine Monkey Patch)

from lmcache.integration.vllm.lmcache_connector_v1 import LMCacheConnectorV1Dynamic
from lmcache.integration.vllm.vllm_v1_adapter import (
    LMCacheConnectorMetadata,
    LMCacheConnectorV1Impl,
)
from lmcache.utils import CacheEngineKey
from lmcache.v1.cache_engine import LMCacheEngine
# LMCache 0.5.6: VLLMPagedMemGPUConnectorV2 is not re-exported at package level
from lmcache.v1.gpu_connector.gpu_connectors import VLLMPagedMemGPUConnectorV2

logger = init_logger(__name__)


def _pd_debug_log_enabled() -> bool:
    """PD 调试日志开关（默认关闭）；与 LMCACHE_PD_VERIFY 相互独立。"""
    return os.environ.get("PD_DEBUG_LOG", "0") == "1"


class LMCacheGpuConnectorV1Dynamic(LMCacheConnectorV1Dynamic):
    def __init__(
        self,
        vllm_config: "VllmConfig",
        role: KVConnectorRole,
        kv_cache_config: Any = None,
    ) -> None:
        # vLLM 0.19 与 0.26 版本都兼容
        logger.info(f"Initializing LMCacheGpuConnectorV1Dynamic for role: {role}")

        from lmcache_gpu.v1.cache_engine import _set_dsa_params_from_vllm_config
        _set_dsa_params_from_vllm_config(vllm_config)

        super().__init__(
            vllm_config=vllm_config,
            role=role,
            kv_cache_config=kv_cache_config,
        )

        # Heartbeat Logic for xpyd_proxy
        if role == KVConnectorRole.WORKER:
            extra_config = vllm_config.kv_transfer_config.kv_connector_extra_config or {}
            self.xpyd_proxy_url = extra_config.get("xpyd_proxy_url", "")
            if self.xpyd_proxy_url:
                lmcache_config = self._lmcache_engine.config
                first_rank_in_charge = lmcache_config.get_extra_config_value(
                    "first_rank_in_charge", False
                )
                lmcache_engine = getattr(self._lmcache_engine, "lmcache_engine", None)
                metadata = getattr(lmcache_engine, "metadata", None)
                if (
                    first_rank_in_charge
                    and metadata is not None
                    and not metadata.is_first_rank()
                ):
                    logger.info(
                        "[XpydProxyClient] Skip heartbeat on non-first rank "
                        "worker_id=%s because first_rank_in_charge is enabled",
                        metadata.worker_id,
                    )
                    return

                self.pd_role = lmcache_config.pd_role
                self.type = "P" if self.pd_role == "sender" else "D"
                
                http_port = extra_config.get("http_port", "8000")
                mooncake_local_ip = lmcache_config.get_extra_config_value("mooncake_local_ip", "127.0.0.1")
                self.mooncake_local_hostname = lmcache_config.get_extra_config_value(
                    "local_hostname", mooncake_local_ip
                )
                self.http_address = f"{mooncake_local_ip}:{http_port}"
                
                self.kv_address = {}
                if self.type == "D":
                    # 这些字段在 LMCacheEngineConfig 上存在但可能为 None
                    # （0.5.6 的 mooncake_store 交接不再使用 P2P peer 地址），
                    # getattr 因属性存在不会取默认值，必须用 or 兜底，
                    # 否则上报 host=None，proxy 会把 receiver_host 传成 None。
                    pd_peer_host = (
                        getattr(lmcache_config, "pd_peer_host", None)
                        or mooncake_local_ip
                    )
                    init_port = getattr(lmcache_config, "pd_peer_init_port", None) or [28300]
                    alloc_port = getattr(lmcache_config, "pd_peer_alloc_port", None) or [28400]
                    self.kv_address = {
                        "host": pd_peer_host,
                        "init_port": init_port,
                        "alloc_port": alloc_port
                    }
                
                self.zmq_context = zmq.Context()
                self._ping_thread = threading.Thread(target=self._ping_loop, daemon=True)
                self._ping_thread.start()
                logger.info(f"[XpydProxyClient] Started heartbeat DEALER to {self.xpyd_proxy_url} as {self.type}")

    def _ping_loop(self):
        sock = self.zmq_context.socket(zmq.DEALER)
        sock.setsockopt_string(zmq.IDENTITY, self.http_address)
        sock.connect(self.xpyd_proxy_url)
        
        while True:
            try:
                free_mem, total_mem = torch.cuda.mem_get_info()
                vram_usage = (total_mem - free_mem) / total_mem
            except Exception as e:
                logger.debug(f"[XpydProxyClient] Failed to get CUDA memory: {e}")
                vram_usage = 0.0

            data = {
                "type": "HEARTBEAT",
                "worker_id": self.http_address,
                "role": self.type,
                "vram_usage": vram_usage,
                "mooncake_local_hostname": self.mooncake_local_hostname,
            }
            if self.type == "D":
                data["kv_address"] = self.kv_address
            import json
            sock.send(json.dumps(data).encode("utf-8"))
            time.sleep(2.0)

    def update_state_after_alloc(
        self, request: "Request", blocks=None, num_external_tokens: int = 0
    ):
        # 签名保持 3 参 (request, blocks, num_external_tokens)：
        #   vllm/v1/core/sched/scheduler.py -> self.connector.update_state_after_alloc(
        #       request, self.kv_cache_manager.get_blocks(request_id),
        #       num_external_computed_tokens)
        # 基类 LMCacheConnectorV1Dynamic 也是 3 参；写成 2 参会抛
        #   TypeError: update_state_after_alloc() takes 3 positional arguments
        #              but 4 were given
        # blocks 只透传给基类（本插件不用），保留以兼容两种调用方式。
        import json
        if hasattr(request, "sampling_params") and hasattr(request.sampling_params, "stop"):
            stops = request.sampling_params.stop
            if stops is not None:
                for s in stops:
                    if isinstance(s, str) and s.startswith("LMC_DISAGG:"):
                        try:
                            spec = json.loads(s[len("LMC_DISAGG:"):])
                            if getattr(request, "kv_transfer_params", None) is None:
                                request.kv_transfer_params = {}
                            request.kv_transfer_params["disagg_spec"] = spec
                        except Exception as e:
                            logger.error(f"Failed to parse LMC_DISAGG stop string: {e}")

        super().update_state_after_alloc(request, blocks, num_external_tokens)

        load_spec = self._lmcache_engine.load_specs.get(request.request_id)
        if (
            num_external_tokens == 0
            and load_spec is not None
            and load_spec.lmcache_cached_tokens > 0
        ):
            load_spec.can_load = True
            load_spec.pd_cleanup_only = True
            logger.info(
                "[PrefixBuffer] Request %s is fully covered by vLLM PrefixBuffer; "
                "send cleanup metadata for %d LMCache-hit tokens.",
                request.request_id,
                load_spec.lmcache_cached_tokens,
            )

# ==========================================
# Monkey patches: LMCacheConnectorV1Impl worker-side cleanup/save hooks
# - start_load_kv releases pushed PDBackend request refs for chunks that vLLM
#   PrefixBuffer already covers. Fully covered requests release all pushed
#   chunks here; partially covered requests release only the covered prefix
#   chunks, and the normal retrieve path releases the remaining chunks.
# - wait_for_save handles disagg_spec=None for direct P requests
# ==========================================

_original_start_load_kv = LMCacheConnectorV1Impl.start_load_kv


def _pd_backend_keys_for_request(
    lmcache_engine,
    request,
    *,
    vllm_covered_only: bool = False,
):
    load_spec = request.load_spec
    if load_spec is None:
        return []

    config = getattr(lmcache_engine, "config", None)
    if (
        config is None
        or not getattr(config, "enable_pd", False)
        or getattr(config, "pd_role", None) != "receiver"
    ):
        return []

    storage_manager = getattr(lmcache_engine, "storage_manager", None)
    if storage_manager is None or "PDBackend" not in storage_manager.storage_backends:
        return []

    token_ids = request.token_ids[: load_spec.lmcache_cached_tokens]
    if len(token_ids) == 0:
        return []

    token_mask = torch.ones(len(token_ids), dtype=torch.bool)
    chunk_infos = list(
        lmcache_engine.token_database.process_tokens(
            token_ids,
            mask=token_mask,
            request_configs=request.request_configs,
        )
    )
    if not vllm_covered_only:
        return [key for _, _, key in chunk_infos]

    chunk_size = getattr(config, "chunk_size", 256)
    covered_tokens = (
        load_spec.vllm_cached_tokens
        // chunk_size
        * chunk_size
    )
    covered_tokens = min(covered_tokens, len(token_ids))
    if covered_tokens <= 0:
        return []

    # TokenDatabase masks can only skip a leading prefix and retrieve the
    # suffix, so they cannot directly express "give me only the covered
    # prefix". Generate all pushed chunk keys above, then select the fully
    # vLLM-covered leading chunks. The uncovered suffix remains owned by the
    # normal LMCache retrieve path, which will release those request refs after
    # the KV is copied into vLLM.
    return [
        key
        for start, end, key in chunk_infos
        if start < covered_tokens and end <= covered_tokens
    ]


def _release_pd_backend_chunks(lmcache_engine, request, keys, reason):
    if not keys:
        return False

    storage_manager = lmcache_engine.storage_manager
    pd_backend = storage_manager.storage_backends["PDBackend"]
    if hasattr(pd_backend, "drop_stale_keys"):
        num_released = pd_backend.drop_stale_keys(keys)
    else:
        num_released = storage_manager.batched_remove(keys, locations=["PDBackend"])
    logger.info(
        "[PDBackend] Released %d/%d pushed chunk refs for request %s because %s.",
        num_released,
        len(keys),
        request.req_id,
        reason,
    )
    return True


def _cleanup_pd_backend_chunks(lmcache_engine, request):
    keys = _pd_backend_keys_for_request(lmcache_engine, request)
    return _release_pd_backend_chunks(
        lmcache_engine,
        request,
        keys,
        "vLLM PrefixBuffer already covers the full LMCache hit",
    )


def _cleanup_pd_backend_vllm_covered_prefix(lmcache_engine, request):
    keys = _pd_backend_keys_for_request(
        lmcache_engine,
        request,
        vllm_covered_only=True,
    )
    return _release_pd_backend_chunks(
        lmcache_engine,
        request,
        keys,
        "vLLM PrefixBuffer covers these leading LMCache chunks",
    )


def _patched_start_load_kv(self, forward_context, **kwargs):
    metadata = self._parent._get_connector_metadata()
    if isinstance(metadata, LMCacheConnectorMetadata) and self.lmcache_engine is not None:
        for request in metadata.requests:
            load_spec = request.load_spec
            if load_spec is None:
                continue
            if getattr(load_spec, "pd_cleanup_only", False):
                _cleanup_pd_backend_chunks(self.lmcache_engine, request)
                request.load_spec = None
                continue

            _cleanup_pd_backend_vllm_covered_prefix(self.lmcache_engine, request)

    return _original_start_load_kv(self, forward_context, **kwargs)


LMCacheConnectorV1Impl.start_load_kv = _patched_start_load_kv

_original_wait_for_save = LMCacheConnectorV1Impl.wait_for_save

# NOTE: the old inlined _patched_wait_for_save was deleted — LMCache 0.5.6
# upstream already guards `request.disagg_spec` with a truthy check
# (vllm_v1_adapter.py), which was the only reason for the inline copy.

# ===== Monkey-patch: VLLMPagedMemGPUConnectorV2._initialize_pointers =====
# DSA 模型 kv_caches 条目数 = num_hidden_layers(MLA) + num_indexer_layers(indexer)
# (LMCache 0.5.6: _initialize_pointers additionally sets engine_kv_format /
# num_blocks / block_size / head_size / block_stride_elems, which to_gpu()
# now requires — compute them with the upstream helpers while keeping the
# DSA-tolerant num_kv != num_layers behavior.)

_original_init_pointers = VLLMPagedMemGPUConnectorV2._initialize_pointers

def _patched_init_pointers(self, kv_caches):
    from lmcache.utils import EngineType
    from lmcache.v1.gpu_connector.utils import (
        get_block_size,
        get_head_size,
        get_num_blocks,
        normalize_kv_and_discover_format,
        resolve_block_stride_and_log_layout,
    )

    # [PD-DEBUG] 打印实际注册的 kv_caches 布局（用于与 TPU 侧逐条比对）
    if _pd_debug_log_enabled():
        try:
            _n = len(kv_caches)
            _first = kv_caches[0]
            _shapes = [
                (tuple(t.shape), tuple(t.stride()), str(t.dtype))
                for t in kv_caches[:4]
            ]
            _bytes_list = [t.numel() * t.element_size() for t in kv_caches]
            import logging as _lg
            _lg.getLogger(__name__).info(
                "[PD-DEBUG] D-side kv_caches: n=%d first_shape=%s first_stride=%s "
                "dtype=%s per_slot_bytes(first4)=%s total_bytes=%d",
                _n, _shapes[0][0], _shapes[0][1], _shapes[0][2],
                _bytes_list[:4], sum(_bytes_list),
            )
        except Exception as _e:
            import logging as _lg
            _lg.getLogger(__name__).warning(
                "[PD-DEBUG] failed to dump kv_caches layout: %s", _e)

    self.device = kv_caches[0].device
    assert self.device.type == "cuda", "The device should be CUDA."
    idx = self.device.index
    if idx in self.kv_cache_pointers_on_gpu:
        return self.kv_cache_pointers_on_gpu[idx]

    self.engine_kv_format, kv_caches = normalize_kv_and_discover_format(
        kv_caches, EngineType.VLLM, layout_hints=self.layout_hints
    )

    num_kv = len(kv_caches)
    if num_kv != self.num_layers:
        self.kv_cache_pointers = torch.empty(
            num_kv, dtype=torch.int64, device="cpu"
        )
    self.kv_cache_pointers.numpy()[:] = [t.data_ptr() for t in kv_caches]
    self.kv_cache_pointers_on_gpu[idx] = torch.empty(
        num_kv, dtype=torch.int64, device=self.device
    )
    self.kv_cache_pointers_on_gpu[idx].copy_(self.kv_cache_pointers)
    self.num_blocks = get_num_blocks(kv_caches, self.engine_kv_format)
    self.block_size = get_block_size(kv_caches, self.engine_kv_format)
    self.head_size = get_head_size(kv_caches, self.engine_kv_format)
    self.block_stride_elems = (
        resolve_block_stride_and_log_layout(
            kv_caches, self.engine_kv_format, layer_idx=0, group_idx=0
        )
        or 0
    )
    if self.use_mla:
        assert kv_caches[0].dim() == 3
        self.page_buffer_size = self.num_blocks * self.block_size
    else:
        assert kv_caches[0].dim() == 5
        self.page_buffer_size = kv_caches[0].shape[1] * kv_caches[0].shape[2]
    return self.kv_cache_pointers_on_gpu[idx]

VLLMPagedMemGPUConnectorV2._initialize_pointers = _patched_init_pointers


_original_lookup = LMCacheEngine.lookup

def nvidia_pp_lookup(
    self,
    tokens=None,
    hashes=None,
    offsets=None,
    search_range=None,
    lookup_id=None,
    pin=False,
    request_configs=None,
    num_computed_tokens=0,
):
    """PP-aware lookup.
    token chunk 对应 pp_stage_count 个 per-stage key,
    必须全部命中且落在同一 location 才算该 chunk 命中。
    非 PP(manifest is None)直接走原实现。
    """
    from lmcache_gpu.v1.pp_hetero.manifest import get_manifest

    manifest = get_manifest()
    if manifest is None:
        # LMCache 0.5.6: LMCacheEngine.lookup no longer accepts
        # num_computed_tokens.
        return _original_lookup(
            self,
            tokens=tokens,
            hashes=hashes,
            offsets=offsets,
            search_range=search_range,
            lookup_id=lookup_id,
            pin=pin,
            request_configs=request_configs,
        )

    assert self.storage_manager is not None
    # PP MVP 只支持 chunked (非 layerwise) 路径
    assert not self.use_layerwise, "PP hetero lookup does not support layerwise"

    if tokens is not None:
        lookup_request_id = self.stats_monitor.on_lookup_request(len(tokens))
    else:
        assert offsets is not None and hashes is not None
        lookup_request_id = self.stats_monitor.on_lookup_request(sum(offsets))

    aligned_computed_tokens = num_computed_tokens
    res = aligned_computed_tokens
    try:
        chunk_info_iterator = self.token_database.process_tokens(
            tokens=tokens,
            hashes=hashes,
            offsets=offsets,
            request_configs=request_configs,
        )
        for start, end, base_key in chunk_info_iterator:
            assert isinstance(base_key, CacheEngineKey)
            if end <= aligned_computed_tokens:
                continue
            # 为该 chunk 构造所有 stage 的 per-stage key
            stage_keys = []
            for stage in range(manifest.pp_stage_count):
                rc = dict(request_configs or {})
                rc["lmcache.tag.pp_stage"] = str(stage)
                stage_keys.append(
                    self.token_database._make_key_by_hash(base_key.chunk_hash, rc)
                )
            # 所有 stage key 必须全部命中，且在同一 location
            hit_chunks, block_mapping = self.storage_manager.batched_contains(
                stage_keys,
                search_range,
                pin,
            )
            if _pd_debug_log_enabled():
                logger.info(
                    "[PP-lookup] chunk start=%d end=%d stage_keys=%s hit_chunks=%d block_mapping=%s",
                    start, end, [k.to_string() for k in stage_keys], hit_chunks, block_mapping,
                )
            if hit_chunks == manifest.pp_stage_count and len(block_mapping) == 1:
                if pin:
                    assert lookup_id is not None, (
                        "lookup_id is required when pin is True"
                    )
                    location = next(iter(block_mapping.keys()))
                    self.lookup_pins[lookup_id][location].extend(stage_keys)
                res = end
                continue
            # 该 chunk 未收齐 → 前缀到此为止
            return res
        return res
    finally:
        self.stats_monitor.on_lookup_finished(lookup_request_id, res)
        if pin:
            self.storage_manager.touch_cache()


# ===== [DSA-LOAD-TIMING] D-side load pipeline timing (single-node H200) =====
# match: nvidia_pp_lookup span (scheduler process, logged per call)
# load:  _patched_start_load_kv total span; scatter accumulated inside
#        dsa_aware_to_gpu; get = total - scatter (residual, incl. bookkeeping).
# All spans are per-node clock diffs; match runs in the scheduler process and
# load/scatter in the worker process — reported on separate log lines and
# deliberately NOT subtracted across processes (plan §5.3).

_DSA_LOAD_ACC = {"scatter_ms": 0.0}


def _timed_nvidia_pp_lookup(self, *args, **kwargs):
    from time import perf_counter

    _t0 = perf_counter()
    try:
        return nvidia_pp_lookup(self, *args, **kwargs)
    finally:
        _ms = (perf_counter() - _t0) * 1000.0
        _lid = kwargs.get("lookup_id") or "?"
        if _pd_debug_log_enabled():
            logger.info(
                "[DSA-LOAD-TIMING] req=%s phase=match ms=%.1f", _lid, _ms)


LMCacheEngine.lookup = _timed_nvidia_pp_lookup


def _patched_start_load_kv_timed(self, forward_context, **kwargs):
    from time import perf_counter

    metadata = self._parent._get_connector_metadata()
    _req_id = "?"
    _tokens = 0
    if isinstance(metadata, LMCacheConnectorMetadata) and metadata.requests:
        _req_id = getattr(metadata.requests[0], "req_id", "?")
        _tokens = len(getattr(metadata.requests[0], "token_ids", []) or [])
    _DSA_LOAD_ACC["scatter_ms"] = 0.0
    _t0 = perf_counter()
    try:
        return _patched_start_load_kv(self, forward_context, **kwargs)
    finally:
        _total = (perf_counter() - _t0) * 1000.0
        _scatter = _DSA_LOAD_ACC["scatter_ms"]
        _get = max(0.0, _total - _scatter)
        if _pd_debug_log_enabled():
            logger.info(
                "[DSA-LOAD-TIMING] req=%s phase=load get=%.1f scatter=%.1f "
                "total=%.1f tokens=%d",
                _req_id, _get, _scatter, _total, _tokens)


LMCacheConnectorV1Impl.start_load_kv = _patched_start_load_kv_timed


# ===== DSA-aware to_gpu: replace C kernel for mixed hidden_dim scatter =====
# The upstream C kernel multi_layer_kv_transfer uses a single scalars_per_token
# (= key_value.size(3) = 656) for ALL layers. For DSA models where indexer
# layers have 132 bytes/token (not 8-byte aligned), the kernel computes wrong
# offsets (slot_idx * 656 instead of slot_idx * 132) and cannot handle the
# non-aligned size. This wrapper replaces the C kernel with a PyTorch-based
# scatter that respects per-layer hidden_dim.

original_to_gpu = VLLMPagedMemGPUConnectorV2.to_gpu


def dsa_aware_to_gpu(self, memory_obj, start, end, **kwargs):
    """把取回的 KV 写入本 worker 的 paged kv_caches。

    拼接对象（assemble_two_stages 的产物，带层位置映射）走拼接分支：
    数据已在 GPU（leader 广播路径）或单次 H2D，随后按层位置映射逐层
    写入各层缓存；其余对象走上游原实现。
    """
    import os
    pd_verify = os.environ.get("LMCACHE_PD_VERIFY", "0") == "1"

    assert memory_obj.tensor is not None
    self.initialize_kvcaches_ptr(**kwargs)
    assert self.kvcaches is not None
    self._initialize_pointers(self.kvcaches)

    slot_mapping = kwargs["slot_mapping"]
    sm = slot_mapping[start:end].to(self.device)

    # 层位置映射优先读 obj 属性（组装直传路径），否则读 meta：leader 留在
    # GPU 上的拼接后 KV 数据与组装对象共享同一 metadata，映射随之继承。
    slots = getattr(memory_obj, "_pd_compact_slots", None)
    if slots is None:
        slots = getattr(getattr(memory_obj, "meta", None),
                        "_pd_compact_slots", None)
    if slots is not None:
        num_tokens = sm.size(0)
        kv_tensor = memory_obj.tensor  # [1, 1, T, Σcontent] uint8
        assert kv_tensor.dim() == 4 and kv_tensor.size(2) >= num_tokens
        flat_gpu = kv_tensor[0, 0, :num_tokens, :].to(self.device)
        from lmcache_gpu.v1.pp_hetero.compact_d2d import scatter_compact
        scatter_compact(flat_gpu, slots, self.kvcaches, sm)

        if pd_verify:
            # [SCATTER-CHECK] 写卡后回读 vs 源行，抽查首/中/尾三层缓存，
            # 定位层位置映射或写入错位。
            for _j in (0, len(slots) // 2, len(slots) - 1):
                _off, _w = slots[_j]
                _kc = self.kvcaches[_j]
                if _kc is None or isinstance(_kc, tuple):
                    continue
                _got = _kc.reshape(-1, _w)[int(sm[0].item())]
                _want = flat_gpu[0, _off:_off + _w]
                _ok = torch.equal(_got, _want)
                logger.info(
                    "[SCATTER-CHECK] slot=%d off=%d w=%d ok=%s "
                    "got8=%s want8=%s",
                    _j, _off, _w, _ok,
                    _got[:8].tolist(), _want[:8].tolist(),
                )

        if pd_verify:
            import struct as struct_mod
            import logging
            log = logging.getLogger("lmcache_gpu")
            idx_w = min(w for _, w in slots)
            mla_slots = [(j, off, w) for j, (off, w) in enumerate(slots)
                         if w != idx_w]
            idx_slots = [(j, off, w) for j, (off, w) in enumerate(slots)
                         if w == idx_w]
            if mla_slots:
                _, off, w = mla_slots[0]
                raw_bytes = flat_gpu[0, off:off + w].cpu().numpy().tobytes()
                log.info(f"[MLA-DIAG] slot={mla_slots[0][0]} token=0 raw_{w}_bytes (compact)")
                log.info(f"  bytes[512:528] as_float32:     {list(struct_mod.unpack('4f', raw_bytes[512:528]))}")
                log.info(f"  bytes[640:656] as_float32:     {list(struct_mod.unpack('4f', raw_bytes[640:656]))}")
            if idx_slots:
                _, off, w = idx_slots[0]
                raw_bytes = flat_gpu[0, off:off + w].cpu().numpy().tobytes()
                log.info(f"[INDEXER-DIAG] slot={idx_slots[0][0]} token=0 raw_{w}_bytes (compact)")
                log.info(f"  bytes[0:8]    fp8_start:    {flat_gpu[0, off:off+8].tolist()}")
                log.info(f"  bytes[128:132] as_float32(last1): {struct_mod.unpack('1f', raw_bytes[128:132])}")
            if mla_slots and len(mla_slots) > 1:
                j, off, w = mla_slots[1]
                torch.cuda.synchronize(self.device)
                slot0 = int(sm[0].item())
                readback = self.kvcaches[j].reshape(-1, w)[slot0].cpu()
                rb_bytes = readback.numpy().tobytes()
                log.info(f"[WRITEBACK-DIAG] layer={j} slot={slot0} (read back AFTER scatter+sync)")
                log.info(f"  bytes[512:528] as_float32:     {list(struct_mod.unpack('4f', rb_bytes[512:528]))}")
                log.info(f"  bytes[640:656] as_float32:     {list(struct_mod.unpack('4f', rb_bytes[640:656]))}")
        return

    kv_tensor = memory_obj.tensor  # [1, num_layers, num_tokens, hidden_dim]
    num_layers = kv_tensor.size(1)
    num_tokens = sm.size(0)

    # Check if kv_caches have mixed hidden_dims (DSA model)
    hd_set = set()
    for kv_cache in self.kvcaches:
        if kv_cache is not None and not isinstance(kv_cache, tuple):
            hd_set.add(kv_cache.size(-1))
    mixed = len(hd_set) > 1

    if mixed:
        raise RuntimeError(
            "mixed-width object without layer-position mapping; the "
            "dim-concat deployment requires the mapping on every object")
    else:
        original_to_gpu(self, memory_obj, start, end, **kwargs)


def _timed_dsa_aware_to_gpu(self, memory_obj, start, end, **kwargs):
    """[DSA-LOAD-TIMING] accumulate scatter (cpu-ddr->HBM + 写 cache)
    span into _DSA_LOAD_ACC; consumed by _patched_start_load_kv_timed."""
    from time import perf_counter

    _t0 = perf_counter()
    try:
        return dsa_aware_to_gpu(self, memory_obj, start, end, **kwargs)
    finally:
        _DSA_LOAD_ACC["scatter_ms"] += (perf_counter() - _t0) * 1000.0


VLLMPagedMemGPUConnectorV2.to_gpu = _timed_dsa_aware_to_gpu