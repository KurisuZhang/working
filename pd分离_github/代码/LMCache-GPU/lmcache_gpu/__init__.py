# SPDX-License-Identifier: Apache-2.0

LMCACHE_GPU_PATCHED = False


def _patch_cache_engine():
    import lmcache_gpu.v1.cache_engine  # noqa: F401

def _patch_pd_backend():
    import lmcache_gpu.v1.patch_pd_backend  # noqa: F401

def _patch_refcount_debug():
    import lmcache_gpu.v1.refcount_debug  # noqa: F401


if not LMCACHE_GPU_PATCHED:
    _patch_cache_engine()
    _patch_pd_backend()
    _patch_refcount_debug()
    LMCACHE_GPU_PATCHED = True
