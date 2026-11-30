"""Offline contract tests. Docker/vLLM are substituted; no NPU is used."""
import csv
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'bench-throughput.sh'


class ThroughputTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.exists(), 'Missing fixed-8K/1K throughput script')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.deploy = self.work / 'deploy'
        self.deploy.mkdir()
        self.script = self.work / 'bench-throughput.sh'
        self.script.write_text(SCRIPT.read_text().replace('/data/glm52-deploy', str(self.deploy)))
        bins = self.work / 'bin'
        bins.mkdir()
        docker = bins / 'docker'
        docker.write_text('''#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
assert a.pop(0) == 'exec'
while a and a[0] == '-e':
    a = a[2:]
assert a.pop(0) == 'glm52'
os.execvp(a[0], a)
''')
        docker.chmod(0o700)
        vllm = bins / 'vllm'
        vllm.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
def value(k): return a[a.index(k)+1]
assert a[:2] == ['bench','serve']
assert value('--random-input-len') == '8192'
assert value('--random-output-len') == '1024'
assert value('--random-range-ratio') == '0'
assert '--ignore-eos' in a and '--save-detailed' in a
assert value('--temperature') == '0'
Path(os.environ['CAPTURE']).write_text(json.dumps(a))
if os.environ.get('MODE') == 'exit7': sys.exit(7)
n = int(value('--num-prompts'))
mode = os.environ.get('MODE','ok')
outs = [1024]*n
ins = [8192]*n
errs = ['']*n
completed = n
if mode == 'short': outs[0] = 16
if mode == 'failed':
    outs[0] = 0
    errs[0] = 'HTTP 500'
    completed -= 1
if mode == 'wrong_input': ins[0] = 1024
p = Path(value('--result-dir').replace('/deploy',os.environ['DEPLOY_TEMP'],1))
p.mkdir(parents=True,exist_ok=True)
data = dict(completed=completed,failed=n-completed,duration=64.0,
    input_lens=ins,output_lens=outs,errors=errs,total_input=sum(ins),
    total_output=sum(outs),output_throughput=sum(outs)/64.0,
    total_token_throughput=(sum(ins)+sum(outs))/64.0,
    p95_ttft_ms=1000,p95_tpot_ms=10,p95_e2el_ms=12000)
(p/'result.json').write_text(json.dumps(data))
''')
        vllm.chmod(0o700)
        self.env = {**os.environ, 'PATH': str(bins)+':'+os.environ['PATH'],
                    'OPENAI_API_KEY': 'TEST_SECRET', 'CAPTURE': str(self.work/'args.json'),
                    'DEPLOY_TEMP': str(self.deploy), 'THROUGHPUT_SERIES': 'test-series'}

    def run_script(self, *args, mode='ok'):
        return subprocess.run(['bash',str(self.script),*map(str,args)],
            env={**self.env,'MODE':mode},text=True,capture_output=True)

    def rows(self):
        p = self.deploy/'ctx-bench/throughput/test-series/summary.csv'
        with p.open() as f:
            return list(csv.DictReader(f))

    def test_default_load_scales_and_concurrency_is_not_fixed_to_eight(self):
        r = self.run_script(16)
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        a = json.loads((self.work/'args.json').read_text())
        self.assertEqual(a[a.index('--max-concurrency')+1],'16')
        self.assertEqual(a[a.index('--num-prompts')+1],'128')
        row = self.rows()[0]
        self.assertEqual(row['valid'],'True')
        self.assertEqual(float(row['output_tok_s']),2048.0)
        self.assertNotIn('TEST_SECRET',r.stdout+r.stderr)

    def test_repeat_labels_keep_evidence_and_change_cache_salt(self):
        salts = []
        for _ in range(2):
            r = self.run_script(4,64,101,'repeat')
            self.assertEqual(r.returncode,0,r.stderr+r.stdout)
            a = json.loads((self.work/'args.json').read_text())
            salts.append(json.loads(a[a.index('--extra-body')+1])['cache_salt'])
        rows = self.rows()
        self.assertEqual(len(rows),2)
        self.assertNotEqual(rows[0]['run_id'],rows[1]['run_id'])
        self.assertNotEqual(salts[0],salts[1])

    def test_incomplete_runs_cannot_be_valid_even_when_cli_exits_zero(self):
        for mode in ('short','failed','wrong_input'):
            with self.subTest(mode=mode):
                r = self.run_script(2,16,42,mode,mode=mode)
                self.assertNotEqual(r.returncode,0)
                self.assertEqual(self.rows()[-1]['valid'],'False')

    def test_cli_failure_exit_code_is_preserved(self):
        r = self.run_script(1,8,42,'failure',mode='exit7')
        self.assertEqual(r.returncode,7,r.stderr+r.stdout)
        self.assertEqual(self.rows()[-1]['valid'],'False')

    def test_request_count_below_concurrency_is_rejected(self):
        r = self.run_script(8,4)
        self.assertNotEqual(r.returncode,0)
        self.assertFalse((self.work/'args.json').exists())


if __name__ == '__main__':
    unittest.main()
