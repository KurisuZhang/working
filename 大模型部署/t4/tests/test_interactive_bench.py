"""Run the shell wrapper with fake external curl/Docker, no GPU or server needed."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

class InteractiveBenchTests(unittest.TestCase):
    def run_bench(self, *, protected=False, completed=10, rejected=False, missing=False):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            data = base / 'data'
            home = base / 'home'
            home.mkdir()
            model = data / 'models/Qwen3.8-27B'
            model.mkdir(parents=True)
            (model / 'tokenizer.json').write_text('{}')
            if protected:
                (home / 'qwen_api.env').write_text('VLLM_API_KEY=test-secret-do-not-log\n')
            bin_dir = base / 'bin'
            bin_dir.mkdir()
            def executable(name, text):
                p = bin_dir / name
                p.write_text(text)
                p.chmod(0o755)
            executable('mountpoint', '#!/bin/sh\nexit 0\n')
            executable('sudo', '#!/bin/sh\nexec "$@"\n')
            executable('curl', '''#!/usr/bin/env python3
import os, sys
if os.environ['REJECTED'] == '1':
    print('401')
    sys.exit(22)
if os.environ['PROTECTED'] == '1' and '/v1/models' in ' '.join(sys.argv):
    headers = ' '.join(sys.argv) + (sys.stdin.read() if '--config' in sys.argv else '')
    if 'Bearer test-secret-do-not-log' not in headers:
        sys.exit(22)
print('{}')
''')
            executable('docker', '''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
pathlib.Path(os.environ['CALLED']).touch()
env = os.environ.copy()
for i, arg in enumerate(args):
    if arg == '--env-file':
        for line in pathlib.Path(args[i+1]).read_text().splitlines():
            k, v = line.split('=', 1)
            env[k] = v
    if arg == '--mount' and 'dst=/results' in args[i+1]:
        result = pathlib.Path(args[i+1].split('src=')[1].split(',')[0])
if env['PROTECTED'] == '1':
    # Execute the actual entrypoint shell setup, replacing only Python benchmark.
    if '--entrypoint' not in args or args[args.index('--entrypoint')+1] != 'bash':
        sys.exit(42)
    command = args[args.index('-c')+1].split('exec python3')[0]
    probe = subprocess.run(['bash', '-c', command + 'test "$OPENAI_API_KEY" = test-secret-do-not-log'], env=env)
    if probe.returncode:
        sys.exit(42)
if env['MISSING'] != '1':
    (result / 'result.json').write_text(json.dumps({'completed': int(env['COMPLETED']), 'failed': 10-int(env['COMPLETED'])}))
''')
            script = (ROOT / 'scripts/interactive_bench.sh').read_text().replace('/home/nd', str(home)).replace('/data', str(data))
            path = base / 'bench.sh'
            path.write_text(script)
            called = base / 'docker-called'
            env = {**os.environ, 'PATH': str(bin_dir)+os.pathsep+os.environ['PATH'],
                   'PROTECTED': str(int(protected)), 'COMPLETED': str(completed),
                   'REJECTED': str(int(rejected)), 'MISSING': str(int(missing)), 'CALLED': str(called)}
            run = subprocess.run(['bash', str(path)], input='10\n4\n8000\n1000\n8000\n', text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            return run, called.exists()

    def test_authenticated_service_receives_key_without_logging_it(self):
        run, called = self.run_bench(protected=True)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertTrue(called)
        self.assertNotIn('test-secret-do-not-log', run.stdout)

    def test_partial_or_total_request_failure_is_nonzero(self):
        for completed in [0, 9]:
            with self.subTest(completed=completed):
                run, _ = self.run_bench(completed=completed)
                self.assertNotEqual(run.returncode, 0, run.stdout)

    def test_missing_result_is_failure(self):
        run, _ = self.run_bench(missing=True)
        self.assertNotEqual(run.returncode, 0, run.stdout)

    def test_unauthorized_preflight_does_not_launch_benchmark(self):
        run, called = self.run_bench(protected=True, rejected=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse(called)

    def test_unprotected_service_still_works(self):
        run, _ = self.run_bench()
        self.assertEqual(run.returncode, 0, run.stdout)

if __name__ == '__main__':
    unittest.main()
