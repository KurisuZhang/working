"""Offline regressions for two-node preflight, cutover and watchdog behavior."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile
import time
import unittest


KIT = Path(__file__).resolve().parents[1] / "deploy-kit"
WEIGHTS = runpy.run_path(str(KIT / "verify-weights.py"))
PIN = json.loads((KIT / "weights-manifest.json").read_bytes())
MODEL = "deepseek-v4.1-flash-1017"


def scrape(engine, running=3, generated=60):
    metrics = {"num_requests_running": running, "num_requests_waiting": 0,
               "kv_cache_usage_perc": 0.12, "prompt_tokens_total": 100,
               "generation_tokens_total": generated}
    labels = f'engine="{engine}",model_name="{MODEL}"'
    return "".join(f"vllm:{key}{{{labels}}} {float(value)}\n" for key, value in metrics.items())


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls"
        self.config = self.root / "cluster.env"
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        CLUSTER_ENV=str(self.config), CALLS=str(self.log), HCCN="/dev/null")
        self.model = self.root / "new-weights"
        self.model.mkdir()
        self.stub("ss", "exit 0")
        self.stub("npu-smi", "exit 0")
        self.stub("docker", 'echo "$*" >> "$CALLS"\nexit 0')
        self.configure()

    def configure(self, rank=0, **overrides):
        template = "cluster.node1.env.example" if rank else "cluster.env"
        values = {"MODEL_ROOT": self.root, "MODEL_PATH": self.model, "DEPLOY_DIR": self.root,
                  "LOG_DIR": self.root / "logs", **overrides}
        self.config.write_text(f"source {shlex.quote(str(KIT / template))}\n" + "".join(
            f"{k}={shlex.quote(str(v))}\n" for k, v in values.items()))

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def script(self, name, *args):
        return subprocess.run(["bash", str(KIT / name), *args], env=self.env,
                              text=True, capture_output=True, timeout=10)

    def test_preflight_checks_each_peer_and_propagates_weight_failure(self):
        self.stub("ping", 'echo "ping $*" >> "$CALLS"')
        for rank, local, peer in [(0, "10.157.127.7", "10.157.127.8"),
                                  (1, "10.157.127.8", "10.157.127.7")]:
            with self.subTest(rank=rank):
                self.configure(rank)
                self.log.write_text("")
                self.stub("ip", f'''echo "ip $*" >> "$CALLS"
case "$*" in
 "-o -4 address show dev bond1") echo "2: bond1 inet {local}/24 scope global" ;;
 "-4 route get {peer} from {local}") echo "{peer} from {local} dev bond1" ;;
 *) exit 1 ;;
esac''')
                result = self.script("preflight.sh")
                self.assertEqual(result.returncode, 1)
                self.assertIn("[FAIL] 权重校验失败", result.stdout)
                self.assertIn("config.json", result.stderr)
                self.assertIn(f"[PASS] {local} → {peer} 使用 bond1", result.stdout)
                self.assertIn(f"ping -I {local} -c 2 -W 2 {peer}\n", self.log.read_text())

    def test_preflight_wrong_interface_or_local_address(self):
        self.stub("ip", 'case "$*" in *address*) echo "2: bond1 inet 10.157.127.77/24" ;; '
                        '*) echo "10.157.127.8 dev bond10" ;; esac')
        self.stub("ping", "exit 0")
        output = self.script("preflight.sh").stdout
        self.assertIn("[FAIL] bond1 上没有本机地址", output)
        self.assertIn("未落在 bond1", output)

    def test_manifest_is_pinned_and_covers_runtime_files(self):
        self.assertEqual(hashlib.sha256((KIT / "weights-manifest.json").read_bytes()).hexdigest(),
                         WEIGHTS["MANIFEST_SHA256"])
        files = PIN["files"]
        shards = [p for p in files if "/" not in p and p.endswith(".safetensors")]
        self.assertEqual(len(shards), 142)
        self.assertEqual(sum(files[p]["size"] for p in shards), 781343665008)
        self.assertEqual(sum("engram" in p for p in shards), 4)
        for p in ("optional/quarot.safetensors", "quant_model_description.json",
                  "tokenizer.json", "quant_model_weights.safetensors.index.json"):
            self.assertRegex(files[p]["sha256"], r"^[a-f0-9]{64}$")
        for config in ("cluster.env", "cluster.node1.env.example"):
            self.assertIn(f'W8A8_REV={PIN["revision"]}\n', (KIT / config).read_text())

    def test_same_size_corruption_and_incomplete_download(self):
        config = self.model / "config.json"
        config.write_bytes(b"{}")
        shard = self.model / "engram.safetensors"
        shard.write_bytes(b"abcd")
        files = {p.name: {"size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                 for p in (config, shard)}
        manifest = {"revision": "fixture", "files": files}
        with contextlib.redirect_stdout(io.StringIO()):
            WEIGHTS["verify"](self.model, "fixture", manifest)
            with self.assertRaisesRegex(ValueError, "版本"):
                WEIGHTS["verify"](self.model, "other", manifest)
            extra_index = self.model / "model.safetensors.index.json"
            extra_index.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "以外的模型文件"):
                WEIGHTS["verify"](self.model, "fixture", manifest)
            extra_index.unlink()
            shard.write_bytes(b"abce")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                WEIGHTS["verify"](self.model, "fixture", manifest)
            shard.write_bytes(b"a")
            with self.assertRaisesRegex(ValueError, "字节数"):
                WEIGHTS["verify"](self.model, "fixture", manifest)
            (self.model / "orphan.incomplete").touch()
            with self.assertRaisesRegex(ValueError, "未完成"):
                WEIGHTS["verify"](self.model, "fixture", manifest)

    def test_new_container_mount_and_small_shm(self):
        (self.model / "config.json").write_text("{}")
        self.stub("df", 'echo "tmpfs 128M 0 128M 0% /dev/shm"')
        self.stub("awk", 'echo 800000000')
        self.stub("docker", 'echo "$*" >> "$CALLS"\n[ "$1 $2" != "container inspect" ]')
        for rank in (0, 1):
            self.configure(rank)
            result = self.script("create-container.sh")
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = self.log.read_text()
            self.assertIn(f"run -d --name dsv41-032-node{rank} ", calls)
            self.assertIn(f"-v {self.model}:{self.model}:ro ", calls)
            self.assertNotIn(f"-v {self.root}:{self.root}", calls)
        self.stub("awk", "echo 10000")
        self.assertIn("MemAvailable", self.script("create-container.sh").stderr)

    def test_legacy_directory_and_live_engine_protected(self):
        legacy = self.root / "DeepSeek-V4.1-Flash-1017-w8a8"
        legacy.symlink_to(self.model, target_is_directory=True)
        (self.model / "config.json").write_text("{}")
        result = self.script("create-container.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("旧部署", result.stderr)
        self.stub("docker", '''echo "$*" >> "$CALLS"
case "$1 $2" in
 "inspect -f") echo true ;;
 "exec dsv41-032-node0") exit 1 ;;
 "exec dsv41-node0") exit 0 ;;
esac''')
        result = self.script("start-engine.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("旧容器 dsv41-node0", result.stderr)
        self.assertNotIn("exec -d ", self.log.read_text())

    def test_legacy_weights_reuse_is_configurable(self):
        legacy = self.root / "DeepSeek-V4.1-Flash-1017-w8a8"
        legacy.symlink_to(self.model, target_is_directory=True)
        (self.model / "config.json").write_text("{}")
        self.stub("df", 'echo "tmpfs 512G 0 512G 0% /dev/shm"')
        self.stub("awk", 'echo 800000000')
        self.stub("docker", 'echo "$*" >> "$CALLS"\n[ "$1 $2" != "container inspect" ]')
        self.configure(ALLOW_LEGACY_WEIGHTS="0")
        denied = self.script("create-container.sh")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("cp -al", denied.stderr)
        self.configure(ALLOW_LEGACY_WEIGHTS="1")
        allowed = self.script("create-container.sh")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("ALLOW_LEGACY_WEIGHTS=1", allowed.stderr)

    def prepare_scrapes(self, samples):
        for i, sample in enumerate(samples):
            (self.root / f"metrics-{i}").write_text(sample)
        self.env["SAMPLES"] = str(self.root)
        self.env["LAST_SAMPLE"] = str(len(samples) - 1)
        self.stub("curl", '''case "$*" in
 */health) echo 200 ;;
 */metrics)
    n=0
    if [ -f "$SAMPLES/count" ]; then read -r n < "$SAMPLES/count"; fi
    cat "$SAMPLES/metrics-$n"
    if [ "$n" -lt "$LAST_SAMPLE" ]; then echo $((n+1)) > "$SAMPLES/count"; fi ;;
 *) exit 1 ;;
esac''')

    def watch_log(self):
        return "".join(p.read_text() for p in (self.root / "logs/monitor").glob("*.log"))

    def test_incomplete_scrape_is_an_error(self):
        self.prepare_scrapes([scrape(0) + scrape(1).replace(' 0.12\n', ' NaN\n')])
        result = self.script("watch-node.sh", "--once")
        self.assertEqual(result.returncode, 1)
        self.assertIn("engine=0 running=3", self.watch_log())
        self.assertIn("COLLECTION ERROR engine=1", self.watch_log())
        self.assertNotIn("STALL DETECTED", self.watch_log())

    def test_stalled_rank_is_not_masked_by_other_rank(self):
        self.prepare_scrapes([scrape(0, generated=n) + scrape(1) for n in range(20)])
        process = subprocess.Popen(["bash", str(KIT / "watch-node.sh"), "--interval", "1",
                                    "--stall-seconds", "1"], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and "STALL DETECTED engine=1" not in self.watch_log():
                time.sleep(.1)
            log = self.watch_log()
            self.assertIn("STALL DETECTED engine=1", log)
            self.assertNotIn("STALL DETECTED engine=0", log)
            self.assertNotIn("COLLECTION ERROR", log)
        finally:
            process.terminate()
            process.wait(timeout=4)

    def test_headless_watcher_does_not_query_api(self):
        self.configure(rank=1)
        self.stub("curl", 'echo "unexpected curl" >> "$CALLS"; exit 1')
        result = self.script("watch-node.sh", "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("node=1 alive=yes", self.watch_log())
        self.assertNotIn("unexpected curl", self.log.read_text())
        self.assertIn("exec dsv41-032-node1 ", self.log.read_text())
