"""Exercise installer downloads without changing the host or using a GPU/network."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ASSET = "Miniforge3-26.9.4-1-Linux-x86_64.sh"
RELEASE = "https://github.com/conda-forge/miniforge/releases/download/26.9.4-1/"


class InstallerTests(unittest.TestCase):
    def run_installer(self, checksum="valid"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / "video data"
        root.mkdir()
        fixtures = base / "release"
        fixtures.mkdir()
        # This fixture stands in for the external Miniforge installer only.
        payload = b'''#!/usr/bin/env bash
set -eu
[[ "$1" == -b && "$2" == -p ]]
mkdir -p "$3/bin" "$3/etc/profile.d"
printf '#!/bin/sh\\nexit 0\\n' > "$3/bin/conda"
chmod +x "$3/bin/conda"
# Stop before the unrelated ComfyUI and GPU installation steps.
printf 'exit 0\\n' > "$3/etc/profile.d/conda.sh"
'''
        (fixtures / ASSET).write_bytes(payload)
        if checksum != "missing":
            digest = hashlib.sha256(payload).hexdigest() if checksum == "valid" else "0" * 64
            (fixtures / (ASSET + ".sha256")).write_text(f"{digest}  ./{ASSET}\n")
        commands = base / "bin"
        commands.mkdir()
        stubs = {
            "uname": '#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo x86_64;; *) exit 1;; esac\n',
            "nvidia-smi": '#!/bin/sh\necho 595.91.07\n',
            "sudo": '#!/bin/sh\nexit 0\n',
            "wget": f'''#!{sys.executable}
import os
from pathlib import Path
import sys
args = sys.argv[1:]
url = args[-1]
allowed = {{"{RELEASE}{ASSET}": "{ASSET}",
           "{RELEASE}{ASSET}.sha256": "{ASSET}.sha256",
           "https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-x86_64.sh": "{ASSET}"}}
name = allowed.get(url)
source = Path(os.environ["RELEASE_FIXTURES"]) / (name or "missing")
if not source.is_file():
    print("404 Not Found: " + url, file=sys.stderr)
    sys.exit(8)
Path(args[args.index("-O") + 1]).write_bytes(source.read_bytes())
''',
        }
        for name, body in stubs.items():
            executable = commands / name
            executable.write_text(body)
            executable.chmod(0o755)
        # Supply Ubuntu metadata while leaving the actual script/checksum code real.
        wrapper = '''source() {
  if [[ "$1" == /etc/os-release ]]; then
    ID=ubuntu
    VERSION_ID=24.04
  else
    local source_path="$1"
    shift
    builtin source "$source_path" "$@"
  fi
}
script="$1"
shift
source "$script"
'''
        result = subprocess.run(
            ["bash", "-c", wrapper, "test-installer", str(ROOT / "scripts/install_ubuntu.sh")],
            cwd=base,
            env={**os.environ, "PATH": str(commands) + os.pathsep + os.environ["PATH"],
                 "VIDEO_ROOT": str(root), "RELEASE_FIXTURES": str(fixtures)},
            capture_output=True, text=True, timeout=20,
        )
        return result, root

    def test_versioned_release_installs_from_a_different_working_directory(self):
        result, root = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((root / "miniforge3/bin/conda").is_file())
        self.assertIn("OK", result.stdout)

    def test_checksum_mismatch_prevents_installation(self):
        result, root = self.run_installer("invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout)
        self.assertFalse((root / "miniforge3").exists())

    def test_missing_checksum_prevents_installation(self):
        result, root = self.run_installer("missing")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("404 Not Found", result.stderr)
        self.assertFalse((root / "miniforge3").exists())


if __name__ == "__main__":
    unittest.main()
