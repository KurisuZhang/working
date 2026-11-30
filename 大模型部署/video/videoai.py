#!/usr/bin/env python3
"""Small, standard-library deployment helpers. No inference or remote access on import."""
import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

KIT = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def align_frames(count):
    if not isinstance(count, int) or count < 1:
        raise ValueError("帧数必须是正整数")
    count = max(5, count)
    return count + ((5 - count) % 17)


def fetch_asset(asset, target, force=False):
    target = Path(target)
    if target.exists():
        if sha256(target) == asset["sha256"]:
            return "already verified"
        if not force:
            raise FileExistsError(f"文件已被修改，拒绝覆盖：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    part = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as output:
            part = Path(output.name)
            request = urllib.request.Request(asset["url"], headers={"User-Agent": "video-ai-learning-kit/1.0"})
            with urllib.request.urlopen(request, timeout=90) as response:
                total = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 64 * 1024 * 1024:
                        raise ValueError("工作流文件异常大，停止下载")
                    output.write(chunk)
        if sha256(part) != asset["sha256"]:
            raise ValueError(f"SHA256 不匹配，未安装文件：{target.name}")
        os.replace(part, target)
        return "downloaded and verified"
    finally:
        if part is not None:
            part.unlink(missing_ok=True)


def inspect_safetensors(path):
    path = Path(path)
    result = {"path": str(path), "valid": False}
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            prefix = stream.read(8)
            if len(prefix) != 8:
                raise ValueError("文件过短")
            header_size = int.from_bytes(prefix, "little")
            if header_size < 2 or header_size > 100_000_000 or header_size + 8 > size:
                raise ValueError("无效或未下载完整的 safetensors 头部")
            header = json.loads(stream.read(header_size))
        if not isinstance(header, dict):
            raise ValueError("Safetensors 头部必须是对象")
        payload = size - 8 - header_size
        spans = []
        bits = {"BOOL": 8, "U8": 8, "I8": 8, "I16": 16, "U16": 16,
                "I32": 32, "U32": 32, "I64": 64, "U64": 64,
                "F16": 16, "BF16": 16, "F32": 32, "F64": 64,
                "F8_E4M3": 8, "F8_E4M3FN": 8, "F8_E5M2": 8,
                "F8_E4M3FNUZ": 8, "F8_E5M2FNUZ": 8, "F8_E8M0": 8,
                "F4_E2M1": 4}
        for name, tensor in header.items():
            if name == "__metadata__":
                if not isinstance(tensor, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in tensor.items()):
                    raise ValueError("无效元数据")
                continue
            if not isinstance(tensor, dict):
                raise ValueError("无效张量描述")
            shape = tensor["shape"]
            dtype = tensor["dtype"]
            if dtype not in bits or not isinstance(shape, list) or not all(type(dim) is int and dim >= 0 for dim in shape):
                raise ValueError("不支持的dtype或无效shape；请用已安装的safetensors进一步检查")
            start, end = tensor["data_offsets"]
            if type(start) is not int or type(end) is not int or not 0 <= start <= end <= payload:
                raise ValueError("张量数据不完整")
            expected = (math.prod(shape) * bits[dtype] + 7) // 8
            if end-start != expected:
                raise ValueError("dtype、shape与数据长度不一致")
            spans.append((start, end))
        cursor = 0
        for start, end in sorted(spans):
            if start != cursor:
                raise ValueError("数据区重叠或存在空洞")
            cursor = end
        if not spans or cursor != payload:
            raise ValueError("数据长度与张量索引不一致")
        result.update(valid=True, bytes=size, tensors=len(spans))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result["error"] = str(exc)
    return result


def instance_command(root, gpu, offline=False):
    if not isinstance(gpu, int) or not 0 <= gpu <= 7:
        raise ValueError("GPU 编号必须为 0—7")
    root = Path(root).resolve()
    instance = root / "instances" / f"gpu{gpu}"
    command = [str(root / "miniforge3/envs/video-h3/bin/python"), str(root / "ComfyUI/main.py"),
               "--listen", "127.0.0.1", "--port", str(8188 + gpu),
               "--models-directory", str(root / "models"),
               "--input-directory", str(instance / "input"),
               "--output-directory", str(instance / "output"),
               "--temp-directory", str(instance),
               "--user-directory", str(instance / "user")]
    if offline:
        command.append("--offline")
    return {"CUDA_VISIBLE_DEVICES": str(gpu)}, command


def model_download_command(binary, model, root):
    # Explicit filenames must be positional. Modern hf treats each --include as
    # one pattern; mixing it with positional filenames can silently omit a file.
    return [str(binary), "download", model["repository"], *model["files"],
            "--revision", model["revision"], "--local-dir", str(Path(root) / "models")]


def graph_errors(graph):
    """Check IDs, endpoints and per-node links; not GPU/node-schema validation."""
    errors = []
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        return ["不是界面工作流 JSON（缺少 nodes 列表）"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    if len(nodes) != len(graph["nodes"]):
        errors.append("重复节点编号")
    links = {}
    boundaries = {-10, -20}
    for edge in graph.get("links", []):
        if isinstance(edge, dict):
            edge = [edge["id"], edge["origin_id"], edge["origin_slot"], edge["target_id"], edge["target_slot"], edge.get("type")]
        if len(edge) < 6:
            errors.append("连线格式错误")
            continue
        ident, origin, out_slot, target, in_slot, _ = edge
        if ident in links:
            errors.append(f"重复连线 {ident}")
        links[ident] = edge
        for node_id, slot, key in ((origin, out_slot, "outputs"), (target, in_slot, "inputs")):
            if node_id in boundaries:
                continue
            if node_id not in nodes:
                errors.append(f"连线 {ident} 指向不存在的节点 {node_id}")
            elif not 0 <= slot < len(nodes[node_id].get(key, [])):
                errors.append(f"连线 {ident} 的端口越界")
    for ident, node in nodes.items():
        for slot, port in enumerate(node.get("inputs", [])):
            link = port.get("link")
            if link is not None and (link not in links or links[link][3:5] != [ident, slot]):
                errors.append(f"节点 {ident} 输入 {slot} 连线不一致")
        for slot, port in enumerate(node.get("outputs", [])):
            for link in port.get("links") or []:
                if link not in links or links[link][1:3] != [ident, slot]:
                    errors.append(f"节点 {ident} 输出 {slot} 连线不一致")
    for child in graph.get("definitions", {}).get("subgraphs", []):
        errors.extend(f"子图 {child.get('name', '?')}: {error}" for error in graph_errors(child))
    return errors


def remove_nodes(graph, ids):
    graph["nodes"] = [n for n in graph["nodes"] if n["id"] not in ids]
    removed = {edge[0] for edge in graph["links"] if edge[1] in ids or edge[3] in ids}
    graph["links"] = [edge for edge in graph["links"] if edge[0] not in removed]
    for node in graph["nodes"]:
        for port in node.get("inputs", []):
            if port.get("link") in removed:
                port["link"] = None
        for port in node.get("outputs", []):
            if port.get("links"):
                port["links"] = [link for link in port["links"] if link not in removed]


def learning_note(graph, text):
    remove_nodes(graph, {n["id"] for n in graph["nodes"] if n["type"] == "MarkdownNote"})
    ident = max(n["id"] for n in graph["nodes"]) + 1
    graph["nodes"].append({"id": ident, "type": "MarkdownNote", "title": "从这里开始 / README",
                           "pos": [-2450, 3850], "size": [650, 330], "flags": {}, "order": 0, "mode": 0,
                           "inputs": [], "outputs": [], "properties": {}, "widgets_values": [text]})
    graph["last_node_id"] = ident
    graph["groups"] = []


def make_learning_workflow(source, kind):
    if kind not in ("t2v", "i2v"):
        raise ValueError("基础学习图只支持 t2v 或 i2v")
    graph = copy.deepcopy(source)
    ids = {s["id"] for s in graph["definitions"]["subgraphs"]}
    outer = next(n for n in graph["nodes"] if n["type"] in ids)
    prompt = ("integrated_multimodal_description: [Shot 1] A small wooden boat floats slowly across a calm lake "
              "at sunrise. The camera remains still. Gentle ripples spread behind the boat.\n"
              "overall_soundscape: Soft water sounds and distant birds.\nnon_diegetic_music: None.") if kind == "t2v" else (
              "The opening image follows the supplied first frame.\n\n"
              "integrated_multimodal_description: [Shot 1] Preserve the subject and scene in the input image. "
              "Use a very slow camera push-in and subtle natural movement. One continuous shot.\n"
              "overall_soundscape: Quiet natural ambience.\nnon_diegetic_music: None.")
    values = outer["widgets_values"]
    values[0], values[3], values[4], values[9] = prompt, 5, 123456, False
    named = outer.get("widgets_values_named", {})
    named.update(prompt=prompt, value_1=5, noise_seed=123456, value=False)
    outer["widgets_values_named"] = named
    outer["title"] = "02 填写提示词 / 5 秒 / Turbo 关闭"
    for node in graph["nodes"]:
        if node["type"] == "LoadImage":
            node["title"] = "01 上传自己的图片"
            node["widgets_values"][0] = "input.png"
            if "widgets_values_named" in node:
                node["widgets_values_named"]["image"] = "input.png"
        elif node["type"] == "ResolutionSelector":
            node["title"] = "画面比例与草稿尺寸 / 0.4 MP"
        elif node["type"] == "SaveVideo":
            node["title"] = "03 输出预览 / 自动保存到服务器"
    # These unused helper nodes belong to the upstream I2V demonstration, not the render path.
    remove_nodes(graph, {n["id"] for n in graph["nodes"] if n["type"] in ("ImageScaleToTotalPixels", "GetImageSize")})
    learning_note(graph, "# H3 学习图\n\n先阅读 docs/BEGINNER_GUIDE.md。" +
                  ("文生视频无需上传图片。" if kind == "t2v" else "在 Load Image 上传自己的图片，并匹配画布比例。") +
                  "\n\n只改 prompt、duration、seed、画面比例；保持模型、内部连线与基础采样。" +
                  "\n\n这是固定官方模板的学习副本，已做静态连线检查，尚未在 GPU 上生成验收。" +
                  "\n\nSave Video 自动写服务器 output，浏览器下载另存到自己电脑。")
    return graph


def make_character_workflow(source):
    graph = copy.deepcopy(source)
    images = [n for n in graph["nodes"] if n["type"] == "LoadImage"]
    remove_nodes(graph, {n["id"] for n in images[1:]})
    image = images[0]
    image["title"] = "01 上传人物照片 / Character photo"
    image["widgets_values"][0] = "character.png"
    if "widgets_values_named" in image:
        image["widgets_values_named"]["image"] = "character.png"
    ref = next(n for n in graph["nodes"] if n["type"] == "MiniMaxH3ReferenceToVideo")
    ref["title"] = "03 替换描述 / Picture 1 = 人物，Video 1 = 动作"
    prompt = ("Recast the central performer in <Video 1> using the appearance shown in <Picture 1>. "
              "Carry the reference outfit and hairstyle through the entire shot. "
              "Match the timing of the original gestures, head turns and expressions. "
              "Retain the location and camera movement. Single continuous shot.")
    ref["widgets_values"][0] = prompt
    if "widgets_values_named" in ref:
        ref["widgets_values_named"]["prompt"] = prompt
    prompt_port = next(port for port in ref["inputs"] if port["name"] == "prompt")
    if prompt_port.get("link") is not None:
        prompt_edge = next(edge for edge in graph["links"] if edge[0] == prompt_port["link"])
        prompt_node = next(n for n in graph["nodes"] if n["id"] == prompt_edge[1])
        prompt_node["widgets_values"][0] = prompt
        prompt_node["title"] = "03 填写替换描述 / Picture 1 + Video 1"
        if "widgets_values_named" in prompt_node:
            prompt_node["widgets_values_named"]["value"] = prompt
    for node in graph["nodes"]:
        if node["type"] == "RandomNoise":
            node["widgets_values"] = [123456, "fixed"]
            node["widgets_values_named"] = {"noise_seed": 123456, "control_after_generate": "fixed"}
    # Native R2V autogrow inputs take IMAGE frame batches, not VIDEO objects.
    input_name = "ref_videos.ref_video_0"
    if not any(port["name"] == input_name for port in ref["inputs"]):
        ref["inputs"].append({"name": input_name, "type": "IMAGE", "shape": 7, "link": None})
    slot = next(i for i, port in enumerate(ref["inputs"]) if port["name"] == input_name)
    nid = max(n["id"] for n in graph["nodes"]) + 1
    lid = max((edge[0] for edge in graph["links"]), default=0) + 1
    video = {"id": nid, "type": "LoadVideo", "pos": [-2450, 4300], "size": [420, 330], "flags": {},
             "order": 0, "mode": 0, "title": "02 上传规范化视频 / guide_124.mp4", "inputs": [],
             "outputs": [{"name": "VIDEO", "type": "VIDEO", "links": [lid]}],
             "properties": {"cnr_id": "comfy-core", "Node name for S&R": "LoadVideo"},
             "widgets_values": ["guide_124.mp4"], "widgets_values_named": {"file": "guide_124.mp4"}}
    split = {"id": nid+1, "type": "GetVideoComponents", "pos": [-1950, 4300], "size": [260, 130],
             "flags": {}, "order": 1, "mode": 0, "title": "视频拆帧 / 24fps input required",
             "inputs": [{"name": "video", "type": "VIDEO", "link": lid}],
             "outputs": [{"name": "images", "type": "IMAGE", "links": [lid+1]},
                         {"name": "audio", "type": "AUDIO", "links": []},
                         {"name": "fps", "type": "FLOAT", "links": []},
                         {"name": "bit_depth", "type": "COMBO", "links": []},
                         {"name": "color_space", "type": "COMBO", "links": []}],
             "properties": {"cnr_id": "comfy-core", "Node name for S&R": "GetVideoComponents"}, "widgets_values": []}
    ref["inputs"][slot]["link"] = lid+1
    graph["nodes"].extend([video, split])
    graph["links"].extend([[lid, nid, 0, nid+1, 0, "VIDEO"], [lid+1, nid+1, 0, ref["id"], slot, "IMAGE"]])
    graph["last_node_id"], graph["last_link_id"] = nid+1, lid+1
    learning_note(graph, "# 原生人物参考学习图\n\n1. 上传人物照片。2. 上传已预处理为 24fps、124 帧的 guide_124.mp4。" +
                  "3. prompt 中 Picture 1 指照片、Video 1 指原视频。\n\n保持 duration=5（输出 124 帧），Turbo 关闭。" +
                  "\n\n这是生成式参考重建，会改变背景细节；不保证像素级保留原视频。原声在最终合成端单独接入。" +
                  "\n\n新增视频输入使用核心 Load Video / Get Video Components。仅完成静态检查，须按验收手册实测。")
    return graph


def api_prompt(data):
    if not isinstance(data, dict):
        raise ValueError("API工作流顶层必须是对象")
    if "nodes" in data or "links" in data:
        raise ValueError("这是界面 JSON，请先在 ComfyUI 导出 API 格式")
    prompt = data.get("prompt", data)
    if not isinstance(prompt, dict) or not prompt or not all(
            isinstance(n, dict) and isinstance(n.get("class_type"), str) and n["class_type"].strip()
            and isinstance(n.get("inputs"), dict) for n in prompt.values()):
        raise ValueError("无效 API 工作流")
    return prompt


def inventory(graph):
    result = []
    def walk(current, scope):
        for node in current.get("nodes", []):
            props = node.get("properties", {})
            result.append({"scope": scope, "id": node["id"], "type": node["type"],
                           "mode": node.get("mode", 0), "source": props.get("cnr_id") or props.get("aux_id") or "unidentified",
                           "title": node.get("title", "")})
        for child in current.get("definitions", {}).get("subgraphs", []):
            walk(child, child.get("name", "subgraph"))
    walk(graph, "root")
    return result


def request_json(url, data=None):
    payload = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def submit_job(server, workflow_path, receipt_path):
    workflow_path, receipt_path = Path(workflow_path), Path(receipt_path)
    if workflow_path.resolve() == receipt_path.resolve():
        raise ValueError("收据不能覆盖输入工作流，请使用新的文件名")
    prompt = api_prompt(read_json(workflow_path))
    server = server.rstrip("/")
    if not server.startswith(("http://", "https://")):
        raise ValueError("server必须是HTTP(S)实例地址")
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {"server": server, "status": "submitting", "submitted_at": time.time()}
    # Exclusive creation reserves a writable receipt before any job is enqueued.
    with receipt_path.open("x", encoding="utf-8") as stream:
        def persist():
            stream.seek(0)
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
        persist()
        try:
            response = request_json(server + "/prompt", {"prompt": prompt})
            if not isinstance(response, dict) or not response.get("prompt_id"):
                raise ValueError(f"提交失败：{response}")
            receipt.update(status="submitted", prompt_id=response["prompt_id"], response=response)
            print(f"任务已提交：{server} prompt_id={response['prompt_id']}", file=sys.stderr)
            persist()
        except Exception as exc:
            receipt.update(status="submission_error_or_unknown", error=str(exc))
            persist()
            raise
    return receipt


def main():
    parser = argparse.ArgumentParser(description="H3 本地部署包；不会自动连接远程服务器")
    parser.add_argument("--root", type=Path, default=Path("/data/video-ai"), help="服务器安装根目录")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch-workflows", help="按固定版本下载并校验原始图，不下载权重")
    commands.add_parser("validate", help="本地检查文件哈希及工作流连线")
    commands.add_parser("build-learning", help="从固定原件生成三份学习图；不修改上游原件")
    commands.add_parser("verify-models", help="检查七个模型的头部与完整数据长度")
    commands.add_parser("download-models", help="通过 hf 镜像下载固定模型；可用 HF_ENDPOINT 覆盖地址")
    commands.add_parser("doctor", help="只读服务器检查，输出实际环境")
    run = commands.add_parser("run", help="启动一个本地 GPU 实例")
    run.add_argument("--gpu", type=int, default=0)
    run.add_argument("--offline", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    submit = commands.add_parser("submit", help="提交已导出的 API JSON；素材须在同实例 input 中")
    submit.add_argument("workflow", type=Path)
    submit.add_argument("--server", default="http://127.0.0.1:8188")
    submit.add_argument("--receipt", type=Path, required=True)
    history = commands.add_parser("history", help="按提交收据查询同一实例的结果")
    history.add_argument("receipt", type=Path)
    args = parser.parse_args()
    if args.command == "fetch-workflows":
        for asset in read_json(KIT / "config/assets.json")["assets"]:
            print(asset["path"], fetch_asset(asset, KIT / asset["path"]))
    elif args.command == "build-learning":
        for name, kind in (("01_h3_t2v.json", "t2v"), ("02_h3_i2v.json", "i2v")):
            graph = make_learning_workflow(read_json(KIT / "workflows/upstream" / name), kind)
            errors = graph_errors(graph)
            if errors:
                raise ValueError(str(errors))
            write_json(KIT / "workflows/learning" / name, graph)
        graph = make_character_workflow(read_json(KIT / "workflows/upstream/03_h3_r2v.json"))
        if graph_errors(graph):
            raise ValueError(str(graph_errors(graph)))
        write_json(KIT / "workflows/learning/03_h3_character_reference.json", graph)
        print("已生成三份学习图；GPU 生成与界面加载仍待服务器验收")
    elif args.command == "validate":
        report = {"scope": "local static checks only; no GPU generation", "assets": [], "learning": []}
        for asset in read_json(KIT / "config/assets.json")["assets"]:
            path = KIT / asset["path"]
            item = {"path": asset["path"], "hash_matches": path.exists() and sha256(path) == asset["sha256"]}
            item["errors"] = graph_errors(read_json(path)) if path.exists() else ["文件不存在"]
            report["assets"].append(item)
        for path in sorted((KIT / "workflows/learning").glob("*.json")):
            report["learning"].append({"path": str(path.relative_to(KIT)), "errors": graph_errors(read_json(path))})
        write_json(KIT / "reports/static-validation.json", report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(any(not x["hash_matches"] or x["errors"] for x in report["assets"]) or any(x["errors"] for x in report["learning"]))
    elif args.command in ("verify-models", "download-models"):
        model = read_json(KIT / "config/models.json")
        if args.command == "download-models":
            hf = Path(sys.executable).parent / "hf"
            binary = str(hf) if hf.exists() else shutil.which("hf")
            if not binary:
                raise ValueError("当前 Python 环境没有 hf，请先安装 huggingface_hub")
            env = os.environ.copy()
            env["HF_ENDPOINT"] = env.get("HF_ENDPOINT") or "https://hf-mirror.com"
            # Mirror metadata can still advertise Xet; avoid the separate CAS path by default.
            env.setdefault("HF_HUB_DISABLE_XET", "1")
            print(f"模型下载地址：{env['HF_ENDPOINT']}", flush=True)
            print(f"HF_HUB_DISABLE_XET={env['HF_HUB_DISABLE_XET']}", flush=True)
            print(f"准备下载清单中的 {len(model['files'])} 个文件，目标：{args.root / 'models'}", flush=True)
            subprocess.run(model_download_command(binary, model, args.root), check=True, env=env)
        result = [inspect_safetensors(args.root / "models" / name) for name in model["files"]]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(not all(item["valid"] for item in result))
    elif args.command == "run":
        env, command = instance_command(args.root, args.gpu, args.offline)
        if args.dry_run:
            print(json.dumps({"environment": env, "argv": command}, ensure_ascii=False, indent=2))
        else:
            for directory in ("input", "output", "temp", "user"):
                (args.root / "instances" / f"gpu{args.gpu}" / directory).mkdir(parents=True, exist_ok=True)
            os.chdir(args.root / "ComfyUI")
            os.execve(command[0], command, {**os.environ, **env})
    elif args.command == "doctor":
        report = {"system": platform.system(), "machine": platform.machine(), "commands": {}}
        for command in (["nvidia-smi", "--query-gpu=index,name,memory.total,driver_version", "--format=csv"],
                        ["nvidia-smi", "topo", "-m"], ["free", "-h"], ["df", "-h", str(args.root)]):
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                report["commands"][" ".join(command)] = {"code": result.returncode, "output": result.stdout or result.stderr}
            except (OSError, subprocess.TimeoutExpired) as exc:
                report["commands"][" ".join(command)] = {"error": str(exc)}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(platform.system() != "Linux" or any(x.get("code", 1) != 0 for x in report["commands"].values()))
    elif args.command == "submit":
        receipt = submit_job(args.server, args.workflow, args.receipt)
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    elif args.command == "history":
        receipt = read_json(args.receipt)
        if not isinstance(receipt, dict) or not receipt.get("prompt_id"):
            raise ValueError("收据没有确认的prompt_id；提交结果可能未知，请先在该实例队列中核对，勿直接重复提交")
        print(json.dumps(request_json(receipt["server"] + "/history/" + receipt["prompt_id"]), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.CalledProcessError, urllib.error.URLError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)
