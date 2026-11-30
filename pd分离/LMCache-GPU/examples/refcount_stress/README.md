# LMCache-GPU Refcount Stress Test

This directory contains a lightweight stress driver and runtime debug switches
for validating `MemoryObj` refcount behavior in the hetero PD decode-side
package.

## Runtime Debug Switches

Set these env vars on the vLLM/LMCache process before starting P and D.

```bash
export LMCACHE_REFCOUNT_DEBUG=1
export LMCACHE_REFCOUNT_DUMP_EVERY=20
```

Optional strict mode:

```bash
export LMCACHE_REFCOUNT_STRICT=1
```

Optional stack traces for suspicious refcount operations:

```bash
export LMCACHE_REFCOUNT_TRACE_STACK=1
```

Meaning:

| Env var | Default | Effect |
| --- | --- | --- |
| `LMCACHE_REFCOUNT_DEBUG` | off | Enables debug probes. |
| `LMCACHE_REFCOUNT_DUMP_EVERY` | `0` | Dumps backend state every N `StorageManager.batched_put()` calls. |
| `LMCACHE_REFCOUNT_STRICT` | off | Raises if `TensorMemoryObj.ref_count_down()` is called when refcount is already non-positive. |
| `LMCACHE_REFCOUNT_TRACE_STACK` | off | Adds a short Python stack to suspicious refcount logs. |

The probes log lines with the `[REFDBG]` prefix. They are installed by
`lmcache_gpu` import, after the normal hetero monkey patches.

## Recommended Small-Chunk Config

For stress testing, make chunk/local CPU pressure easy to trigger:

```yaml
chunk_size: 8
save_unfull_chunk: true
local_cpu: true
max_local_cpu_size: 0.05
enable_pd: true
```

For MooncakeStore coverage, also enable:

```yaml
remote_url: "mooncakestore://<MOONCAKE_SERVER_IP>:50051/"
```

Run each case with `remote_url` off and on. The off run is the PD-only baseline;
the on run covers `RemoteBackend -> MooncakeStore`.

## Stress Driver

The script calls the outer `xpyd_proxy` OpenAI-compatible `/v1/completions`
endpoint. In the current hetero setup, `xpyd_proxy` replaces the older proxy
under `LMCache-TPU/examples/hetero`, so point `--base-url` at the
`xpyd_proxy` HTTP service. The default `xpyd_proxy/conf/config.yaml` HTTP port
is `8000`.

```bash
python3 LMCache-GPU/examples/refcount_stress/stress_openai_refcount.py \
  --base-url http://<XPYD_PROXY_HOST>:8000 \
  --model /data/Qwen3-0.6B \
  --mode all \
  --requests 200 \
  --concurrency 16 \
  --prompt-tokens 96 \
  --shared-tokens 64 \
  --suffix-tokens 16 \
  --max-tokens 1
```

If P/D vLLM logs are also written to files, pass both for keyword counting:

```bash
python3 LMCache-GPU/examples/refcount_stress/stress_openai_refcount.py \
  --base-url http://<XPYD_PROXY_HOST>:8000 \
  --model /data/Qwen3-0.6B \
  --mode repeat \
  --requests 1000 \
  --concurrency 32 \
  --log-file /path/to/prefill.log \
  --log-file /path/to/decode.log
```

To scan existing logs without sending any request:

```bash
python3 LMCache-GPU/examples/refcount_stress/stress_openai_refcount.py \
  --scan-log-only \
  --log-file /path/to/prefill.log \
  --log-file /path/to/decode.log
```

## Modes

| Mode | Purpose |
| --- | --- |
| `repeat` | Same prompt many times. Exercises vLLM PrefixBuffer hit and PD cleanup-only path. |
| `shared` | Same prefix, different suffixes. Exercises partial chunk/block overlap. |
| `evict` | Many unique prompts, then revisit the first prompt. Exercises LocalCPU eviction and remote/global recovery. |
| `mixed` | Alternates repeated, shared-prefix, and cold prompts. Exercises interleaving/races. |
| `all` | Runs all of the above in sequence. |

## What To Check

Hard failures:

```text
Ref count of MemoryObj .* is negative
ref_count_down_on_non_positive
Failed to allocate memory object
```

Expected useful signals:

```text
[REFDBG] StorageManager.batched_put
[REFDBG] LocalCPU.remove
[REFDBG] Remote.batched_submit_put_task
[REFDBG] PDBackend.drop_stale_keys
PrefixBuffer already covers the LMCache hit
Released ... pushed chunk refs
Evicting ... chunks from cpu memory
Released Prefill slot
[HTTP Stream] Decode stream finished
```

Pass criteria:

```text
negative_refcount == 0
ref_count_down_on_non_positive == 0
lmcache_retrieve_short == 0
PDBackend.data does not grow without bound
LocalCPU allocated bytes reaches a plateau under evict mode
RemoteBackend put_tasks returns to a small/stable value
No long-running allocation retry loop
xpyd_prefill_slot_release matches ZMQ PULL / dispatched request count
xpyd_dispatch_failed is 0 in a healthy capacity run
xpyd_decode_timeout is 0
```

## Suggested Matrix

Run at least:

```text
remote_url off / on
TP=1 / TP>1
repeat / shared / evict / mixed
```

For TP>1, keep:

```yaml
first_rank_in_charge: true
```
