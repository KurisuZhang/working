#!/usr/bin/env python3
"""Rebuild project1's explicit, core-only workflow; read-only server preflight."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from videoai import graph_errors

UPSTREAM = ROOT / 'workflows/upstream/04_bfs_character_swap_v1.1.json'
UPSTREAM_SHA = 'cb674118f2f328d65204d7af8c437e0ef665a46a7bd9f7132c69b77e9aca90ec'
OUTPUT = ROOT / 'project1'


def body_prompt():
    doc = (ROOT / 'docs/upstream/BFS-character-swap.md').read_text()
    template = doc.split('```text\n', 1)[1].split('\n```', 1)[0]
    details = ('Male, middle-aged, moderately stocky build, rounded face, broad forehead, '
               'receding short black hair with some grey at the sides, dark eyes, clean-shaven, '
               'light-to-medium skin tone, grey suit jacket, open-collar white shirt, no necktie')
    return template.replace('{details}', details) + (
        ' Replace only the central standing dancer who wears a dark suit and red tie in the guide. '
        'Do not replace the backup dancers, including people lying or kneeling on the stage. '
        'For clothing not visible in the reference, use matching grey suit trousers and plain black leather shoes. '
        'These lower-body clothes are target styling instructions, not observed reference details. '
        'Keep the grey suit and white shirt consistent throughout. No added text or logos.')


def build():
    raw = UPSTREAM.read_bytes()
    if hashlib.sha256(raw).hexdigest() != UPSTREAM_SHA:
        raise ValueError('Upstream workflow changed; inspect before rebuilding project1')
    upstream = json.loads(raw)
    originals = {n['id']: n for n in upstream['nodes']}
    ids = [1, 2, 3, 29, 9, 64, 586, 349, 400, 81, 11, 13, 15, 181, 14, 22, 45, 540, 539]
    nodes = {i: copy.deepcopy(originals[i]) for i in ids}
    for n in nodes.values():
        n['flags'] = {}
        n['mode'] = 0
        n['properties'] = {'cnr_id': 'comfy-core', 'ver': '0.42.1', 'Node name for S&R': n['type']}
        # Converted widgets return to widgets; all data inputs remain explicit sockets.
        n['inputs'] = [p for p in n.get('inputs', []) if 'widget' not in p]
        for p in n['inputs']:
            p['link'] = None
        for p in n['outputs']:
            p['links'] = []
        n.pop('widgets_values_named', None)

    def extra(i, kind, inputs, outputs, values, named):
        nodes[i] = {'id': i, 'type': kind, 'pos': [0, 0], 'size': [330, 140],
                    'flags': {}, 'order': 0, 'mode': 0,
                    'inputs': [{'name': name, 'type': typ, 'link': None} for name, typ in inputs],
                    'outputs': [{'name': name, 'type': typ, 'links': []} for name, typ in outputs],
                    'properties': {'cnr_id': 'comfy-core', 'ver': '0.42.1', 'Node name for S&R': kind},
                    'widgets_values': values, 'widgets_values_named': named}

    extra(900, 'LoadVideo', [], [('VIDEO', 'VIDEO')], ['guide_124.mp4'], {'file': 'guide_124.mp4'})
    extra(901, 'GetVideoComponents', [('video', 'VIDEO')],
          [('images', 'IMAGE'), ('audio', 'AUDIO'), ('fps', 'FLOAT'), ('bit_depth', 'COMBO'), ('color_space', 'COMBO')], [], {})
    # Crop in the workflow; the source photograph is never edited on disk.
    extra(902, 'ImageCrop', [('image', 'IMAGE')], [('IMAGE', 'IMAGE')], [550, 950, 160, 20],
          {'width': 550, 'height': 950, 'x': 160, 'y': 20})

    settings = {
        1: {'clip_name': 'qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors', 'type': 'minimax', 'device': 'default'},
        2: {'unet_name': 'minimax_h3_ref2va_pruned_int8_convrot.safetensors', 'weight_dtype': 'default'},
        3: {'vae_name': 'minimax_h3_video_vae_int8_convrot.safetensors'},
        29: {'vae_name': 'minimax_h3_audio_vae_fp32.safetensors'},
        9: {'shift_video': 12, 'shift_audio': 3},
        64: {'lora_name': 'minimax_h3_dmd_ref2va_8step_turbo_pruned.safetensors', 'strength_model': 1.0},
        586: {'lora_name': 'minimax_h3_character_swap_v1.1_ref2va_fro.safetensors', 'strength_model': 1.0},
        349: {'image': '曾毓群 1.webp'},
        400: {'prompt': body_prompt(), 'width': 1024, 'height': 576, 'length': 124, 'ref_image_size': 'match'},
        81: {'frame_idx': 0}, 11: {'cfg': 1.0}, 13: {'noise_seed': 123456},
        15: {'sampler_name': 'euler'}, 181: {'scheduler': 'simple', 'steps': 8, 'denoise': 1.0},
        540: {'fps': 24, 'bit_depth': 8, 'color_space': 'sRGB', 'codec': 'none'},
        539: {'filename_prefix': 'project1/zeng_grey_suit', 'format': 'auto', 'format.codec': 'auto', 'codec': 'auto'},
    }
    for i, values in settings.items():
        nodes[i]['widgets_values_named'] = values
        nodes[i]['widgets_values'] = list(values.values())
    nodes[13]['widgets_values'].append('fixed')
    nodes[349]['widgets_values'].append('image')

    graph = {'id': 'd1593e80-8815-4311-a974-296da7b47dc1', 'revision': 0, 'nodes': list(nodes.values()),
             'links': [], 'groups': [], 'config': {}, 'extra': {'ds': {'scale': 0.6, 'offset': [50, 50]}}, 'version': 0.4}
    api = {str(i): {'class_type': n['type'], 'inputs': copy.deepcopy(n.get('widgets_values_named', {}))} for i, n in nodes.items()}

    def link(source, output, target, name):
        dest = nodes[target]
        slot = next(i for i, p in enumerate(dest['inputs']) if p['name'] == name)
        typ = nodes[source]['outputs'][output]['type']
        if dest['inputs'][slot]['type'] != typ:
            raise ValueError(f'Port type mismatch at {target}:{name}')
        ident = len(graph['links']) + 1
        graph['links'].append([ident, source, output, target, slot, typ])
        nodes[source]['outputs'][output]['links'].append(ident)
        dest['inputs'][slot]['link'] = ident
        api[str(target)]['inputs'][name] = [str(source), output]

    for edge in [(2,0,9,'model'),(9,0,64,'model'),(64,0,586,'model'),
                 (349,0,902,'image'),(902,0,400,'ref_images.ref_image_0'),
                 (1,0,400,'clip'),(3,0,400,'vae'),(29,0,400,'audio_vae'),
                 (900,0,901,'video'),(901,0,81,'image'),(400,0,81,'positive'),
                 (400,1,81,'latent'),(3,0,81,'vae'),
                 (586,0,11,'model'),(81,0,11,'positive'),(81,0,11,'negative'),
                 (586,0,181,'model'),(13,0,14,'noise'),(11,0,14,'guider'),
                 (15,0,14,'sampler'),(181,0,14,'sigmas'),(400,1,14,'latent_image'),
                 (14,0,22,'av_latent'),(22,0,45,'samples'),(3,0,45,'vae'),
                 (45,0,540,'images'),(901,1,540,'audio'),(540,0,539,'video')]:
        link(*edge)
    layout = {
        349: (0,80,'① 上传灰西装原图'),902:(0,560,'裁切参考图：保留头部，避开水印'),
        900:(0,880,'② 只上传 guide_124.mp4，勿上传整片'),901:(420,880,'原片帧与原声'),
        1:(420,80,'H3 专用文本编码器'),3:(420,270,'已有 INT8 视频 VAE'),29:(420,440,'音频 VAE'),
        2:(850,80,'Ref2VA 主模型'),9:(850,250,'作者 Sigma Shift'),64:(850,420,'DMD Ref2VA 8-step LoRA'),
        586:(850,600,'Character Swap v1.1：1.0'),400:(1300,80,'③ 人物描述 / 1024×576 / 124帧'),
        81:(1300,850,'原片动作引导 frame_idx=0'),11:(1770,80,'CFG=1'),13:(1770,280,'固定种子'),
        15:(1770,440,'Euler'),181:(1770,580,'Simple / 8步'),14:(2180,80,'采样'),
        22:(2580,80,'分离画面 latent'),45:(2580,260,'解码画面'),540:(2580,450,'24fps + 原片音乐'),
        539:(2580,700,'④ 保存曾毓群灰西装样片')}
    for order, (i,n) in enumerate(nodes.items()):
        x,y,title = layout[i]
        n.update(pos=[x,y], title=title, order=order, size=[390,170])
        api[str(i)]['_meta'] = {'title': title}
    nodes[349]['size'] = [350,430]
    nodes[400]['size'] = [420,690]
    nodes[14]['size'] = [330,500]
    nodes[539]['size'] = [420,360]
    note = {'id': 903, 'type':'MarkdownNote','pos':[0,1170],'size':[800,300],'flags':{},'order':len(nodes),'mode':0,
            'inputs':[],'outputs':[], 'properties':{}, 'widgets_values':[
                '# Project1 · 全身替换（AI生成）\n先按 README 下载两份 LoRA，上传灰西装原图和已准备的 guide_124.mp4。\n'
                '全部计算节点来自 ComfyUI v0.42.1 核心，不需要 KJ/VHS/RMBG。\n'
                '输入视频必须为 1024×576、24fps、124帧。不要直接上传95秒原片。\n'
                '照片2仅供人工核对，不参与生成。原声只进入最终合成。\n'
                '裤子/鞋子未在照片完整展示，灰裤黑皮鞋是生成设定。首轮检查脸、转头、衣服、舞步和背景。\n'
                '静态检查不等于服务器运行通过；详情见 project1/README.md。']}
    graph['nodes'].append(note)
    graph.update(last_node_id=903, last_link_id=len(graph['links']))
    errors = graph_errors(graph)
    if errors:
        raise ValueError(errors)
    return graph, api


def preflight_errors(api, info):
    """Check registration and exposed model/input dropdowns; never queues inference."""
    errors = []
    for ident, node in api.items():
        kind = node['class_type']
        if kind not in info:
            errors.append(f'{ident}: missing node {kind}')
            continue
        schema = info[kind].get('input', {})
        exposed = {**schema.get('required', {}), **schema.get('optional', {})}
        for name, value in node['inputs'].items():
            entry = exposed.get(name)
            options = None
            if entry:
                if isinstance(entry[0], list):
                    options = entry[0]
                elif entry[0] == 'COMBO' and len(entry) > 1:
                    options = entry[1].get('options')
            if options is not None and not isinstance(value, list) and value not in options:
                errors.append(f'{ident} {kind}.{name}: unavailable {value}')
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('build')
    check = sub.add_parser('preflight')
    check.add_argument('--url', default='http://127.0.0.1:8188')
    check.add_argument('--api', type=Path, default=OUTPUT/'zeng_character_swap.api.json')
    args = parser.parse_args()
    if args.command == 'build':
        graph, api = build()
        for name, data in [('zeng_character_swap.json', graph), ('zeng_character_swap.api.json', api)]:
            (OUTPUT/name).write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n')
        (OUTPUT/'prompt.txt').write_text(body_prompt()+'\n')
        print(f'Built {len(api)} core nodes, {len(graph["links"])} links; GPU/UI unverified')
    else:
        url = args.url.rstrip('/')+'/object_info'
        with urllib.request.urlopen(url, timeout=20) as response:
            info = json.load(response)
        errors = preflight_errors(json.loads(args.api.read_text()), info)
        print(json.dumps({'passed': not errors, 'errors': errors,
                          'scope': 'registration and dropdowns only; no model load or inference'}, ensure_ascii=False, indent=2))
        return int(bool(errors))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
