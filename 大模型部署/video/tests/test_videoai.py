"""Behavior checks: catch corrupt downloads, broken graphs and unsafe instance isolation."""
import hashlib
import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_app():
    path = ROOT / "videoai.py"
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location("videoai", path)
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    return app


class AppTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app()
        self.assertIsNotNone(self.app, "videoai.py has not been implemented")

    def test_frame_grid_rejects_silent_120_to_124_mismatch(self):
        self.assertEqual(self.app.align_frames(120), 124)
        self.assertEqual(self.app.align_frames(124), 124)
        self.assertEqual(self.app.align_frames(240), 243)
        with self.assertRaises(ValueError):
            self.app.align_frames(0)

    def test_model_download_passes_every_file_as_positional_filename(self):
        self.assertTrue(callable(getattr(self.app, "model_download_command", None)), "explicit filename command builder is missing")
        model={"repository":"example/video", "revision":"fixed-revision",
               "files":["diffusion_models/first.safetensors","vae/second.safetensors","loras/third.safetensors"]}
        command=self.app.model_download_command("hf",model,Path("/data/video-ai"))
        # The CLI accepts explicit filenames OR a repeatable one-value include option.
        parser=argparse.ArgumentParser()
        parser.add_argument("verb")
        parser.add_argument("repo")
        parser.add_argument("filenames",nargs="*")
        parser.add_argument("--revision")
        parser.add_argument("--local-dir")
        parser.add_argument("--include",action="append")
        parsed=parser.parse_intermixed_args(command[1:])
        self.assertEqual(parsed.filenames,["diffusion_models/first.safetensors","vae/second.safetensors","loras/third.safetensors"])
        self.assertIsNone(parsed.include)
        self.assertEqual(parsed.revision,"fixed-revision")
        self.assertEqual(parsed.local_dir,"/data/video-ai/models")

    def test_model_download_child_uses_mirror_without_xet_and_honors_overrides(self):
        # Catch a missing child environment or an override overwritten by the default.
        for endpoint, expected, xet_setting, expected_xet in (
                (None, "https://hf-mirror.com", None, "1"),
                ("", "https://hf-mirror.com", None, "1"),
                ("https://huggingface.co", "https://huggingface.co", "0", "0")):
            with self.subTest(endpoint=endpoint, xet=xet_setting), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                hf = base / "hf"
                hf.write_text("#!" + sys.executable + "\n" + '''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
Path(os.environ["HF_TEST_RECEIPT"]).write_text(json.dumps({
    "endpoint": os.environ.get("HF_ENDPOINT"),
    "disable_xet": os.environ.get("HF_HUB_DISABLE_XET"), "argv": args}))
target = Path(args[args.index("--local-dir") + 1])
for name in args[2:args.index("--revision")]:
    path = target / name
    path.parent.mkdir(parents=True, exist_ok=True)
    header = json.dumps({"x": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    path.write_bytes(len(header).to_bytes(8, "little") + header + b"\\0" * 4)
''')
                hf.chmod(0o755)
                receipt = base / "hf-call.json"
                with patch.dict(os.environ, {"HF_TEST_RECEIPT": str(receipt)}):
                    if endpoint is None:
                        os.environ.pop("HF_ENDPOINT", None)
                    else:
                        os.environ["HF_ENDPOINT"] = endpoint
                    if xet_setting is None:
                        os.environ.pop("HF_HUB_DISABLE_XET", None)
                    else:
                        os.environ["HF_HUB_DISABLE_XET"] = xet_setting
                    with patch.object(sys, "executable", str(base / "python")), \
                         patch.object(sys, "argv", ["videoai.py", "--root", str(base), "download-models"]), \
                         redirect_stdout(io.StringIO()):
                        self.assertEqual(self.app.main(), 0)
                call = json.loads(receipt.read_text())
                self.assertEqual(call["endpoint"], expected)
                self.assertEqual(call["disable_xet"], expected_xet)
                self.assertEqual(call["argv"][:2], ["download", "Comfy-Org/MiniMax-H3"])
                self.assertNotIn("--include", call["argv"])
                self.assertIn("diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors", call["argv"])
                self.assertEqual(len(list((base / "models").rglob("*.safetensors"))), 7)

    def test_instance_paths_are_disjoint_and_bind_one_gpu(self):
        first = self.app.instance_command(Path("/data/video-ai"), 0)
        second = self.app.instance_command(Path("/data/video-ai"), 7)
        self.assertEqual(first[0]["CUDA_VISIBLE_DEVICES"], "0")
        self.assertEqual(second[0]["CUDA_VISIBLE_DEVICES"], "7")
        for flag in ("--input-directory", "--output-directory", "--user-directory"):
            self.assertNotEqual(first[1][first[1].index(flag)+1], second[1][second[1].index(flag)+1])
        self.assertIn("8195", second[1])
        self.assertIn("127.0.0.1", second[1])
        self.assertEqual(first[1][first[1].index("--temp-directory")+1], "/data/video-ai/instances/gpu0")
        with self.assertRaises(ValueError):
            self.app.instance_command(Path("/data/video-ai"), -1)
        with self.assertRaises(ValueError):
            self.app.instance_command(Path("/data/video-ai"), 8)

    def test_corrupt_asset_is_never_installed(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "upstream.json"
            source.write_text('{"nodes": [], "links": []}')
            target = base / "dest.json"
            asset = {"url": source.as_uri(), "sha256": "0"*64}
            with self.assertRaises(ValueError):
                self.app.fetch_asset(asset, target)
            self.assertFalse(target.exists())

    def test_valid_asset_is_fetched_and_modified_copy_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "upstream.json"
            payload = b'{"nodes": [], "links": []}'
            source.write_bytes(payload)
            target = base / "nested" / "dest.json"
            asset = {"url": source.as_uri(), "sha256": hashlib.sha256(payload).hexdigest()}
            self.app.fetch_asset(asset, target)
            self.assertEqual(target.read_bytes(), payload)
            target.write_text("user edit")
            with self.assertRaises(FileExistsError):
                self.app.fetch_asset(asset, target)
            self.assertEqual(target.read_text(), "user edit")

    def test_model_verification_detects_truncated_tensor_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "model.safetensors"
            header = json.dumps({"x": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
            header += b" " * ((-len(header)) % 8)
            path.write_bytes(len(header).to_bytes(8, "little") + header + b"\0\0\0\0")
            self.assertTrue(self.app.inspect_safetensors(path)["valid"])
            path.write_bytes(path.read_bytes()[:-1])
            self.assertFalse(self.app.inspect_safetensors(path)["valid"])

    def test_model_verification_rejects_wrong_shape_overlap_and_nonobject_header(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"bad.safetensors"
            cases = [
                {"x": {"dtype": "F32", "shape": [1000000], "data_offsets": [0,4]}},
                {"x": {"dtype": "F32", "shape": [1], "data_offsets": [0,4]},
                 "y": {"dtype": "F32", "shape": [1], "data_offsets": [0,4]}},
                [],
                {"x": {"dtype": "UNKNOWN", "shape": [1], "data_offsets": [0,4]}}
            ]
            for header_value in cases:
                header=json.dumps(header_value).encode()
                path.write_bytes(len(header).to_bytes(8,"little")+header+b"\0"*4)
                self.assertFalse(self.app.inspect_safetensors(path)["valid"], repr(header_value))

    def test_workflow_rejects_dangling_link_but_accepts_embedded_subgraph(self):
        graph = {"nodes": [{"id": 1, "type": "LoadImage", "inputs": [], "outputs": [{"links": [9]}]},
                           {"id": 2, "type": "SaveImage", "inputs": [{"link": 9}], "outputs": []}],
                 "links": [[9, 1, 0, 2, 0, "IMAGE"]]}
        self.assertEqual(self.app.graph_errors(graph), [])
        graph["links"][0][3] = 999
        self.assertTrue(self.app.graph_errors(graph))

    def test_ui_workflow_cannot_accidentally_be_submitted_as_api_prompt(self):
        with self.assertRaises(ValueError):
            self.app.api_prompt({"nodes": [], "links": []})
        self.assertEqual(self.app.api_prompt({"1": {"class_type": "SaveImage", "inputs": {}}}),
                         {"1": {"class_type": "SaveImage", "inputs": {}}})
        for value in ([], None, {"1": {"class_type": False, "inputs": []}}):
            try:
                self.app.api_prompt(value)
            except ValueError:
                pass
            except Exception as exc:
                self.fail(f"Invalid JSON should give ValueError, got {type(exc).__name__}")
            else:
                self.fail("Invalid API node types were accepted")

    def test_submit_protects_previous_receipt_and_source_workflow(self):
        self.assertTrue(callable(getattr(self.app, "submit_job", None)), "receipt reservation is missing")
        with tempfile.TemporaryDirectory() as temp:
            workflow=Path(temp)/"api.json"
            original='{"1":{"class_type":"SaveImage","inputs":{}}}'
            workflow.write_text(original)
            receipt=Path(temp)/"job.json"
            receipt.write_text('{"prompt_id":"old-job"}')
            with patch.object(self.app,"request_json",side_effect=AssertionError("must reject before enqueue")):
                with self.assertRaises(FileExistsError):
                    self.app.submit_job("http://127.0.0.1:8188",workflow,receipt)
                with self.assertRaises(ValueError):
                    self.app.submit_job("http://127.0.0.1:8188",workflow,workflow)
            self.assertEqual(receipt.read_text(),'{"prompt_id":"old-job"}')
            self.assertEqual(workflow.read_text(),original)

    def test_submit_receipt_keeps_instance_and_marks_unknown_network_outcome(self):
        self.assertTrue(callable(getattr(self.app, "submit_job", None)), "receipt reservation is missing")
        with tempfile.TemporaryDirectory() as temp:
            workflow=Path(temp)/"api.json"
            workflow.write_text('{"1":{"class_type":"SaveImage","inputs":{}}}')
            receipt=Path(temp)/"job.json"
            with patch.object(self.app,"request_json",return_value={"prompt_id":"new-job"}):
                self.app.submit_job("http://127.0.0.1:8195/",workflow,receipt)
            self.assertEqual(json.loads(receipt.read_text())["server"],"http://127.0.0.1:8195")
            self.assertEqual(json.loads(receipt.read_text())["prompt_id"],"new-job")
            uncertain=Path(temp)/"uncertain.json"
            with patch.object(self.app,"request_json",side_effect=OSError("timeout")):
                with self.assertRaises(OSError):
                    self.app.submit_job("http://127.0.0.1:8195",workflow,uncertain)
            self.assertEqual(json.loads(uncertain.read_text())["status"],"submission_error_or_unknown")

    def test_environment_creation_ignores_external_named_env_directory(self):
        script=ROOT/"scripts/create_environment.sh"
        self.assertTrue(script.exists(),"explicit-prefix environment helper is missing")
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/"deployment"
            conf=root/"miniforge3/etc/profile.d/conda.sh"
            conf.parent.mkdir(parents=True)
            conf.write_text('''conda() {
  shift
  if [[ "$1" == "--prefix" || "$1" == "-p" ]]; then
    target="$2"
  else
    target="$CONDA_ENVS_PATH/$2"
  fi
  mkdir -p "$target/bin"
  printf '#!/bin/sh\\nexit 0\\n' > "$target/bin/python"
  chmod +x "$target/bin/python"
}
''')
            alternate=Path(temp)/"other-environments"
            import os
            result=subprocess.run(["bash",str(script),str(root)],env={**os.environ,"CONDA_ENVS_PATH":str(alternate)},capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertTrue((root/"miniforge3/envs/video-h3/bin/python").exists())
            self.assertFalse(alternate.exists())

    def test_learning_t2v_keeps_model_family_and_changes_effective_prompt(self):
        self.assertTrue(callable(getattr(self.app, "make_learning_workflow", None)), "learning builder is missing")
        path = ROOT / "workflows/upstream/01_h3_t2v.json"
        graph = self.app.make_learning_workflow(json.loads(path.read_text()), "t2v")
        self.assertEqual(self.app.graph_errors(graph), [])
        subgraph_ids = {s["id"] for s in graph["definitions"]["subgraphs"]}
        outer = next(n for n in graph["nodes"] if n["type"] in subgraph_ids)
        self.assertIn("wooden boat", outer["widgets_values"][0])
        self.assertEqual(outer["widgets_values"][3], 5)
        self.assertIs(outer["widgets_values"][9], False)
        self.assertIn("fl2va", outer["widgets_values"][5])

    def test_learning_r2v_contains_real_video_chain_and_no_second_character(self):
        path = ROOT / "workflows/upstream/03_h3_r2v.json"
        self.assertTrue(path.exists(), "fixed upstream fixture has not been fetched")
        graph = self.app.make_character_workflow(json.loads(path.read_text()))
        self.assertEqual(self.app.graph_errors(graph), [])
        nodes = {n["id"]: n for n in graph["nodes"]}
        video = next(n for n in nodes.values() if n["type"] == "LoadVideo")
        split = next(n for n in nodes.values() if n["type"] == "GetVideoComponents")
        ref = next(n for n in nodes.values() if n["type"] == "MiniMaxH3ReferenceToVideo")
        links = graph["links"]
        self.assertTrue(any(l[1] == video["id"] and l[3] == split["id"] for l in links))
        ref_slot = next(i for i, p in enumerate(ref["inputs"]) if p["name"] == "ref_videos.ref_video_0")
        self.assertTrue(any(l[1] == split["id"] and l[2] == 0 and l[3] == ref["id"] and l[4] == ref_slot for l in links))
        images = [n for n in nodes.values() if n["type"] == "LoadImage"]
        self.assertEqual(len(images), 1)
        self.assertEqual(video["widgets_values"][0], "guide_124.mp4")
        prompt_port = next(p for p in ref["inputs"] if p["name"] == "prompt")
        prompt_link = next(e for e in links if e[0] == prompt_port["link"])
        effective_prompt = nodes[prompt_link[1]]["widgets_values"][0]
        self.assertIn("<Video 1>", effective_prompt)
        self.assertNotIn("<Picture 2>", effective_prompt)


if __name__ == "__main__":
    unittest.main()
