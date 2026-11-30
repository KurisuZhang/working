# SPDX-License-Identifier: Apache-2.0
"""Runtime refcount/debug probes for hetero PD stress testing.

This module is intentionally env-gated. Importing it without
LMCACHE_REFCOUNT_DEBUG set does not patch LMCache behavior.
"""

from collections import Counter
import os
import threading
import traceback
from typing import Any, Iterable

from lmcache.logging import init_logger

logger = init_logger(__name__)

_PATCHED = False
_COUNTER_LOCK = threading.Lock()
_BATCHED_PUT_COUNT = 0


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def enabled() -> bool:
    return _env_flag("LMCACHE_REFCOUNT_DEBUG")


def strict_enabled() -> bool:
    return _env_flag("LMCACHE_REFCOUNT_STRICT")


def _trace_enabled() -> bool:
    return _env_flag("LMCACHE_REFCOUNT_TRACE_STACK")


def _dump_every() -> int:
    raw = os.getenv("LMCACHE_REFCOUNT_DUMP_EVERY", "0")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _short_key(key: Any, limit: int = 96) -> str:
    try:
        value = key.to_string()
    except Exception:
        value = str(key)
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _obj_state(memory_obj: Any) -> str:
    if memory_obj is None:
        return "obj=None"
    meta = getattr(memory_obj, "meta", getattr(memory_obj, "metadata", None))
    if meta is None:
        return f"type={type(memory_obj).__name__} meta=None"
    try:
        ref_count = memory_obj.get_ref_count()
    except Exception:
        ref_count = getattr(meta, "ref_count", "unknown")
    pin_count = getattr(meta, "pin_count", "unknown")
    address = getattr(meta, "address", "unknown")
    phy_size = getattr(meta, "phy_size", "unknown")
    shape = getattr(meta, "shape", "unknown")
    parent = getattr(memory_obj, "parent_allocator", None)
    parent_name = type(parent).__name__ if parent is not None else "None"
    return (
        f"type={type(memory_obj).__name__} addr={address} ref={ref_count} "
        f"pin={pin_count} phy={phy_size} shape={shape} parent={parent_name}"
    )


def _histogram(memory_objs: Iterable[Any]) -> str:
    refs: Counter[Any] = Counter()
    pins: Counter[Any] = Counter()
    count = 0
    for memory_obj in memory_objs:
        count += 1
        meta = getattr(memory_obj, "meta", getattr(memory_obj, "metadata", None))
        try:
            refs[memory_obj.get_ref_count()] += 1
        except Exception:
            refs[getattr(meta, "ref_count", "unknown")] += 1
        pins[getattr(meta, "pin_count", "unknown")] += 1
    return f"count={count} ref_hist={dict(refs)} pin_hist={dict(pins)}"


def _maybe_stack() -> str:
    if not _trace_enabled():
        return ""
    stack = "".join(traceback.format_stack(limit=8))
    return "\n" + stack


def dump_storage_state(storage_manager: Any, reason: str) -> None:
    """Best-effort StorageManager state dump."""
    if storage_manager is None:
        logger.info("[REFDBG] dump reason=%s storage_manager=None", reason)
        return

    backends = getattr(storage_manager, "storage_backends", {})
    backend_names = list(backends.keys())
    allocator_backend = getattr(storage_manager, "allocator_backend", None)
    logger.info(
        "[REFDBG] dump reason=%s backends=%s allocator=%s",
        reason,
        backend_names,
        type(allocator_backend).__name__ if allocator_backend is not None else "None",
    )

    for name, backend in backends.items():
        if hasattr(backend, "data") and hasattr(backend, "data_lock"):
            with backend.data_lock:
                objs = list(backend.data.values())
                keys = list(backend.data.keys())
            logger.info(
                "[REFDBG] backend=%s pd_data %s sample_keys=%s",
                name,
                _histogram(objs),
                [_short_key(key) for key in keys[:5]],
            )

        if hasattr(backend, "hot_cache") and hasattr(backend, "cpu_lock"):
            with backend.cpu_lock:
                objs = list(backend.hot_cache.values())
                keys = list(backend.hot_cache.keys())
            allocator = getattr(backend, "memory_allocator", None)
            allocated = getattr(allocator, "total_allocated_size", "unknown")
            active = getattr(allocator, "num_active_allocations", "unknown")
            logger.info(
                "[REFDBG] backend=%s local_cpu %s allocated=%s active=%s "
                "sample_keys=%s",
                name,
                _histogram(objs),
                allocated,
                active,
                [_short_key(key) for key in keys[:5]],
            )

        if hasattr(backend, "put_tasks") and hasattr(backend, "lock"):
            with backend.lock:
                put_tasks = list(backend.put_tasks)
            logger.info(
                "[REFDBG] backend=%s remote_put_tasks count=%d sample_keys=%s",
                name,
                len(put_tasks),
                [_short_key(key) for key in put_tasks[:5]],
            )


def _sample_objs(keys: Iterable[Any], objs: Iterable[Any], limit: int = 3) -> str:
    parts = []
    for idx, (key, obj) in enumerate(zip(keys, objs, strict=False)):
        if idx >= limit:
            break
        parts.append(f"{_short_key(key)} => {_obj_state(obj)}")
    return "; ".join(parts)


def _install_tensor_ref_guard() -> None:
    from lmcache.v1.memory_management import TensorMemoryObj

    original_ref_count_down = TensorMemoryObj.ref_count_down

    if getattr(TensorMemoryObj.ref_count_down, "_refdbg_patched", False):
        return

    def refdbg_ref_count_down(self):
        before = self.get_ref_count()
        if before <= 0:
            message = f"[REFDBG] ref_count_down_on_non_positive {_obj_state(self)}"
            if strict_enabled():
                raise RuntimeError(message + _maybe_stack())
            logger.error(message + _maybe_stack())
        return original_ref_count_down(self)

    refdbg_ref_count_down._refdbg_patched = True  # type: ignore[attr-defined]
    TensorMemoryObj.ref_count_down = refdbg_ref_count_down


def _install_storage_manager_probe() -> None:
    from lmcache.v1.storage_backend.storage_manager import StorageManager

    original = StorageManager.batched_put
    if getattr(StorageManager.batched_put, "_refdbg_patched", False):
        return

    def refdbg_batched_put(self, keys, memory_objs, transfer_spec=None, location=None):
        global _BATCHED_PUT_COUNT
        with _COUNTER_LOCK:
            _BATCHED_PUT_COUNT += 1
            count = _BATCHED_PUT_COUNT

        logger.info(
            "[REFDBG] StorageManager.batched_put begin count=%d num_keys=%d "
            "location=%s transfer_spec=%s sample=%s",
            count,
            len(keys),
            location,
            type(transfer_spec).__name__ if transfer_spec is not None else "None",
            _sample_objs(keys, memory_objs),
        )
        result = original(self, keys, memory_objs, transfer_spec, location)
        logger.info(
            "[REFDBG] StorageManager.batched_put end count=%d sample=%s",
            count,
            _sample_objs(keys, memory_objs),
        )
        every = _dump_every()
        if every > 0 and count % every == 0:
            dump_storage_state(self, reason=f"batched_put#{count}")
        return result

    refdbg_batched_put._refdbg_patched = True  # type: ignore[attr-defined]
    StorageManager.batched_put = refdbg_batched_put


def _install_local_cpu_probe() -> None:
    from lmcache.v1.storage_backend.local_cpu_backend import LocalCPUBackend

    if not getattr(LocalCPUBackend.submit_put_task, "_refdbg_patched", False):
        original_submit = LocalCPUBackend.submit_put_task

        def refdbg_submit_put_task(self, key, memory_obj):
            logger.info(
                "[REFDBG] LocalCPU.submit_put_task begin key=%s %s",
                _short_key(key),
                _obj_state(memory_obj),
            )
            result = original_submit(self, key, memory_obj)
            logger.info(
                "[REFDBG] LocalCPU.submit_put_task end key=%s %s hot_cache=%d",
                _short_key(key),
                _obj_state(memory_obj),
                len(getattr(self, "hot_cache", {})),
            )
            return result

        refdbg_submit_put_task._refdbg_patched = True  # type: ignore[attr-defined]
        LocalCPUBackend.submit_put_task = refdbg_submit_put_task

    if not getattr(LocalCPUBackend.remove, "_refdbg_patched", False):
        original_remove = LocalCPUBackend.remove

        def refdbg_remove(self, key, force=True):
            memory_obj = self.hot_cache.get(key)
            before = _obj_state(memory_obj)
            can_evict = getattr(memory_obj, "can_evict", None)
            logger.info(
                "[REFDBG] LocalCPU.remove begin key=%s force=%s can_evict=%s %s",
                _short_key(key),
                force,
                can_evict,
                before,
            )
            result = original_remove(self, key, force)
            logger.info(
                "[REFDBG] LocalCPU.remove end key=%s removed=%s",
                _short_key(key),
                result,
            )
            return result

        refdbg_remove._refdbg_patched = True  # type: ignore[attr-defined]
        LocalCPUBackend.remove = refdbg_remove

    if not getattr(LocalCPUBackend.allocate, "_refdbg_patched", False):
        original_allocate = LocalCPUBackend.allocate

        def refdbg_allocate(self, shapes, dtypes, fmt=None, eviction=True, busy_loop=True):
            allocator = getattr(self, "memory_allocator", None)
            before_allocated = getattr(allocator, "total_allocated_size", "unknown")
            before_active = getattr(allocator, "num_active_allocations", "unknown")
            result = original_allocate(self, shapes, dtypes, fmt, eviction, busy_loop)
            after_allocated = getattr(allocator, "total_allocated_size", "unknown")
            after_active = getattr(allocator, "num_active_allocations", "unknown")
            if result is None or before_allocated != after_allocated:
                logger.info(
                    "[REFDBG] LocalCPU.allocate result=%s eviction=%s busy_loop=%s "
                    "allocated=%s->%s active=%s->%s",
                    _obj_state(result),
                    eviction,
                    busy_loop,
                    before_allocated,
                    after_allocated,
                    before_active,
                    after_active,
                )
            return result

        refdbg_allocate._refdbg_patched = True  # type: ignore[attr-defined]
        LocalCPUBackend.allocate = refdbg_allocate


def _install_remote_probe() -> None:
    from lmcache.v1.storage_backend.remote_backend import RemoteBackend

    original = RemoteBackend.batched_submit_put_task
    if getattr(RemoteBackend.batched_submit_put_task, "_refdbg_patched", False):
        return

    def refdbg_batched_submit_put_task(self, keys, memory_objs, transfer_spec=None):
        with self.lock:
            pending_before = len(self.put_tasks)
        logger.info(
            "[REFDBG] Remote.batched_submit_put_task begin num_keys=%d "
            "pending=%d sample=%s",
            len(keys),
            pending_before,
            _sample_objs(keys, memory_objs),
        )
        result = original(self, keys, memory_objs, transfer_spec)
        with self.lock:
            pending_after = len(self.put_tasks)
        logger.info(
            "[REFDBG] Remote.batched_submit_put_task end pending=%d sample=%s",
            pending_after,
            _sample_objs(keys, memory_objs),
        )
        return result

    refdbg_batched_submit_put_task._refdbg_patched = True  # type: ignore[attr-defined]
    RemoteBackend.batched_submit_put_task = refdbg_batched_submit_put_task


def _install_pd_probe() -> None:
    from lmcache.v1.storage_backend.pd_backend import PDBackend

    if not getattr(PDBackend.put, "_refdbg_patched", False):
        original_put = PDBackend.put

        def refdbg_put(self, key, mem_obj):
            result = original_put(self, key, mem_obj)
            with self.data_lock:
                data_size = len(self.data)
            logger.info(
                "[REFDBG] PDBackend.put key=%s data_size=%d %s",
                _short_key(key),
                data_size,
                _obj_state(mem_obj),
            )
            return result

        refdbg_put._refdbg_patched = True  # type: ignore[attr-defined]
        PDBackend.put = refdbg_put

    if hasattr(PDBackend, "drop_stale_keys") and not getattr(
        PDBackend.drop_stale_keys, "_refdbg_patched", False
    ):
        original_drop = PDBackend.drop_stale_keys

        def refdbg_drop_stale_keys(self, keys):
            with self.data_lock:
                before = len(self.data)
            result = original_drop(self, keys)
            with self.data_lock:
                after = len(self.data)
            logger.info(
                "[REFDBG] PDBackend.drop_stale_keys keys=%d released=%s "
                "data_size=%d->%d sample_keys=%s",
                len(keys),
                result,
                before,
                after,
                [_short_key(key) for key in list(keys)[:5]],
            )
            return result

        refdbg_drop_stale_keys._refdbg_patched = True  # type: ignore[attr-defined]
        PDBackend.drop_stale_keys = refdbg_drop_stale_keys


def install_refcount_debug() -> None:
    global _PATCHED
    if _PATCHED or not enabled():
        return

    _install_tensor_ref_guard()
    _install_storage_manager_probe()
    _install_local_cpu_probe()
    _install_remote_probe()
    _install_pd_probe()
    _PATCHED = True
    logger.warning(
        "[REFDBG] LMCache hetero refcount debug probes enabled. strict=%s "
        "dump_every=%d trace_stack=%s",
        strict_enabled(),
        _dump_every(),
        _trace_enabled(),
    )


install_refcount_debug()
