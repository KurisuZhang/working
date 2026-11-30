"""Protect project1 graph wiring, source-audio routing and clip alignment."""
import importlib.util
import json
from pathlib import Path
import unittest
import sys
import subprocess
import tempfile
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from videoai import graph_errors


def module(name):
    path = ROOT / 'scripts' / (name + '.py')
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.app = module('project1_workflow')
        self.assertIsNotNone(self.app, 'project1 workflow builder is missing')

    def test_guide_and_reference_reach_sampler_and_original_audio_reaches_output(self):
        graph, api = self.app.build()
        self.assertEqual(graph_errors(graph), [])
        self.assertEqual(api['81']['inputs']['image'], ['901', 0])
        self.assertEqual(api['400']['inputs']['ref_images.ref_image_0'], ['902', 0])
        self.assertEqual(api['14']['inputs']['latent_image'], ['400', 1])
        self.assertEqual(api['81']['inputs']['latent'], ['400', 1])
        self.assertEqual(api['11']['inputs']['positive'], ['81', 0])
        self.assertEqual(api['540']['inputs']['audio'], ['901', 1])
        self.assertNotIn('audio', api['81']['inputs'])
        self.assertEqual(api['400']['inputs']['length'], 124)
        self.assertEqual(api['540']['inputs']['fps'], 24)
        self.assertEqual(api['181']['inputs']['steps'], 8)
        # Follow every API dependency; cycles or disconnected loader branches are errors.
        seen, active = set(), set()
        def visit(key):
            self.assertNotIn(key, active)
            if key in seen:
                return
            active.add(key)
            for value in api[key]['inputs'].values():
                if isinstance(value, list):
                    self.assertIn(value[0], api)
                    visit(value[0])
            active.remove(key)
            seen.add(key)
        visit('539')
        self.assertEqual(seen, set(api))
        for node in graph['nodes']:
            if node['type'] == 'MarkdownNote':
                continue
            self.assertEqual(node['properties']['cnr_id'], 'comfy-core')
            for name, value in node.get('widgets_values_named', {}).items():
                self.assertEqual(api[str(node['id'])]['inputs'][name], value)

    def test_static_export_link_types_and_crop_preserve_head(self):
        graph, api = self.app.build()
        nodes = {n['id']: n for n in graph['nodes']}
        for _, source, output, target, slot, kind in graph['links']:
            self.assertEqual(nodes[source]['outputs'][output]['type'], kind)
            self.assertEqual(nodes[target]['inputs'][slot]['type'], kind)
        crop = api['902']['inputs']
        self.assertEqual((crop['x'], crop['y'], crop['width'], crop['height']), (160, 20, 550, 950))
        self.assertEqual(api['3']['inputs']['vae_name'], 'minimax_h3_video_vae_int8_convrot.safetensors')
        self.assertNotIn('Downloads/', json.dumps(api))

    def test_preflight_detects_missing_model_and_node_without_submitting(self):
        _, api = self.app.build()
        info = {n['class_type']: {'input': {'required': {}, 'optional': {}}} for n in api.values()}
        info['UNETLoader']['input']['required']['unet_name'] = [['wrong-model.safetensors'], {}]
        del info['MiniMaxH3AddGuide']
        errors = self.app.preflight_errors(api, info)
        self.assertTrue(any('MiniMaxH3AddGuide' in e for e in errors))
        self.assertTrue(any('minimax_h3_ref2va' in e for e in errors))


    def test_preflight_checks_v3_combo_options_including_empty_video_list(self):
        api = {'900': {'class_type': 'LoadVideo', 'inputs': {'file': 'guide_124.mp4'}}}
        info = {'LoadVideo': {'input': {'required': {'file': ['COMBO', {'options': []}]}}}}
        self.assertTrue(any('guide_124.mp4' in e for e in self.app.preflight_errors(api, info)))
        info['LoadVideo']['input']['required']['file'][1]['options'] = ['guide_124.mp4']
        self.assertEqual(self.app.preflight_errors(api, info), [])


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.app = module('project1_media')
        self.assertIsNotNone(self.app, 'project1 media preparation is missing')

    def test_rejects_short_source_and_nonfinite_or_negative_offsets(self):
        for start in (-1, float('nan'), float('inf'), 91):
            with self.subTest(start=start), self.assertRaises(ValueError):
                self.app.validate_window(95, start)
        self.app.validate_window(95, 10)

    def test_video_and_audio_use_same_nonzero_offset_and_no_frame_padding(self):
        commands = self.app.prepare_commands('ffmpeg', Path('input file.mp4'), Path('/tmp/out'), 10, True)
        self.assertEqual(len(commands), 2)
        for cmd in commands:
            self.assertEqual(cmd[cmd.index('-ss') + 1], '10')
            self.assertIn('-n', cmd)
        self.assertEqual(commands[0][commands[0].index('-frames:v') + 1], '124')
        self.assertIn('fps=24', commands[0][commands[0].index('-vf') + 1])
        self.assertNotIn('tpad', ' '.join(commands[0]))
        self.assertIn('0:a:0', commands[1])
        silent = self.app.prepare_commands('ffmpeg', Path('input.mp4'), Path('/tmp/out'), 0, False)
        self.assertIn('anullsrc=r=48000:cl=stereo', silent[1])


class MediaIntegrationTests(unittest.TestCase):
    def test_real_silent_clip_prepares_audio_and_refuses_to_overwrite(self):
        app = module('project1_media')
        if app is None:
            self.fail('media module missing')
        try:
            ffmpeg = app.ffmpeg_binary()
            import av
        except (ValueError, ImportError):
            self.skipTest('requires FFmpeg/imageio-ffmpeg and PyAV for integration fixture')
        with tempfile.TemporaryDirectory() as work:
            source = Path(work)/'silent.mp4'
            subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                '-i', 'testsrc2=size=128x72:rate=30', '-t', '6', '-c:v', 'libx264', str(source)], check=True)
            before = source.read_bytes()
            dest = Path(work)/'prepared'
            report = app.prepare(source, dest, 0.5)
            self.assertTrue(report['silence_generated'])
            self.assertEqual(report['guide']['frames'], 124)
            self.assertEqual(report['guide']['fps'], '24/1')
            with wave.open(str(dest/'original_audio.wav')) as audio:
                self.assertEqual(audio.getnframes(), 248000)
                self.assertEqual(set(audio.readframes(248000)), {0})
            with self.assertRaises(ValueError):
                app.prepare(source, dest, 0.5)
            self.assertEqual(source.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
