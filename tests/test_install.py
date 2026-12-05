from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def test_dependency_failure_preserves_working_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data = home / "data/omatube"
            previous = [
                data / "app/backend/main.py", data / "app/.venv/bin/deno",
                data / ".installed-version", data / "browser-extension/manifest.json",
                home / ".local/bin/omatube",
            ]
            for path in previous:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("previous version")
            runtime = home / "runtime"
            runtime.mkdir()
            env = {"HOME": tmp, "XDG_DATA_HOME": str(data.parent), "XDG_RUNTIME_DIR": str(runtime),
                   "PIP_NO_INDEX": "1", "PIP_NO_CACHE_DIR": "1", "PIP_CONFIG_FILE": os.devnull,
                   "TEST_PYTHON": sys.executable}
            # Headless CI has no player. These preflight dependencies aren't used before pip.
            result = subprocess.run(
                ["bash", "-c", """
                    python() { "$TEST_PYTHON" "$@"; }
                    export -f python
                    mpv() { :; }
                    ffmpeg() { :; }
                    ffprobe() { :; }
                    source "$0" --backend-only
                """, str(ROOT / "install.sh")], env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("No matching distribution", result.stderr)
            for path in previous:
                self.assertEqual(path.read_text(), "previous version")
            self.assertEqual(list((data / "backend-releases").iterdir()), [])
