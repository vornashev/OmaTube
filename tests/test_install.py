from pathlib import Path
import os
import signal
import subprocess
import sys
import tempfile
import time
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


    def test_recover_interrupted_activation_and_interrupted_rollback(self):
        if "--exchange" not in subprocess.check_output(["mv", "--help"], text=True):
            self.skipTest("Omarchy activation requires GNU mv --exchange")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data = home / "data/omatube"
            builds = data / "backend-releases"
            old, new = builds / "build.00000001", builds / "build.00000002"
            public = {"bin/omatube": home / ".local/bin/omatube",
                      "browser-extension": data / "browser-extension",
                      "browser-extension-firefox": data / "browser-extension-firefox",
                      "omatube-firefox.xpi": data / "omatube-firefox.xpi",
                      ".installed-version": data / ".installed-version"}
            live = data / "app"
            for name, link in public.items():
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(live / name)
            for build in (old, new):
                (build / "bin").mkdir(parents=True)
                for name in public:
                    (build / name).write_text(build.name)
                cli = build / "bin/omatube"
                cli.write_text('#!/bin/sh\necho "$1" >> "$HOME/calls"\n')
                cli.chmod(0o755)
            # An installer died after exchanging the selector, before committing.
            live.symlink_to(new)
            pending = data / ".activation-pending"
            pending.mkdir()
            (pending / "selector").symlink_to(old)
            (pending / "build").write_text(new.name)
            (pending / "was-running").touch()
            env = {"HOME": tmp, "XDG_DATA_HOME": str(data.parent), "XDG_RUNTIME_DIR": tmp}
            # Kill a new recovery process immediately after its real rollback rename.
            crash = subprocess.run(["bash", "-c", """
                mv() { command mv "$@" && kill -KILL "$BASHPID"; }
                source "$0" --recover
            """, str(ROOT / "install.sh")], env=env)
            self.assertEqual(crash.returncode, -signal.SIGKILL)
            self.assertTrue(pending.exists())
            for name, link in public.items():
                self.assertEqual(link.resolve(), old / name)
            for _ in range(2):
                subprocess.run([ROOT / "install.sh", "--recover"], env=env, check=True)
            self.assertEqual((home / "calls").read_text().splitlines(), ["stop", "start"])
            self.assertFalse(pending.exists())
            self.assertFalse(new.exists())
            self.assertEqual(live.resolve(), old)

    def test_start_holds_lock_until_ready_and_uninstall_holds_it_until_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {"HOME": tmp, "XDG_DATA_HOME": tmp, "XDG_RUNTIME_DIR": tmp}
            release = home / "build"
            app = home / "omatube/app"
            app.parent.mkdir()
            app.symlink_to(release)
            cli = home / ".local/bin/omatube"
            cli.parent.mkdir(parents=True)
            cli.symlink_to(ROOT / "bin/omatube")
            (release / ".venv/bin").mkdir(parents=True)
            (release / ".venv/bin/python").symlink_to(sys.executable)
            (release / "backend").mkdir()
            (release / "backend/main.py").write_text("""
import os, socket, time
from pathlib import Path
home = Path(os.environ["HOME"])
(home / "spawned").write_text(str(os.getpid()))
while not (home / "allow-ready").exists(): time.sleep(0.01)
with socket.socket(socket.AF_UNIX) as server:
    server.bind(str(home / "omatube/backend.sock"))
    server.listen()
    while True: server.accept()[0].close()
""")
            def wait_for(path):
                for _ in range(500):
                    if path.exists(): return
                    time.sleep(0.01)
                self.fail(f"Timed out waiting for {path.name}")

            # Pause the real uninstall script in its first desktop operation.
            uninstall_cmd = ["bash", "-c", """
                omarchy() {
                    touch "$HOME/removing"
                    while [[ ! -e "$HOME/allow-remove" ]]; do sleep 0.02; done
                }
                source "$0"
            """, str(ROOT / "uninstall.sh")]
            def launch(cmd):
                child = subprocess.Popen(cmd, env=env)
                self.addCleanup(child.wait)
                self.addCleanup(child.kill)
                return child

            starting = launch([cli, "start"])
            wait_for(home / "spawned")
            pid = int((home / "spawned").read_text())
            def stop_fixture():
                try: os.kill(pid, signal.SIGTERM)
                except ProcessLookupError: pass
            self.addCleanup(stop_fixture)
            removing = launch(uninstall_cmd)
            with self.assertRaises(subprocess.TimeoutExpired): removing.wait(timeout=0.2)
            self.assertFalse((home / "removing").exists())
            (home / "allow-ready").touch()
            self.assertEqual(starting.wait(timeout=5), 0)
            wait_for(home / "removing")
            installing = launch([ROOT / "install.sh", "--recover"])
            with self.assertRaises(subprocess.TimeoutExpired): installing.wait(timeout=0.2)
            self.assertTrue(app.exists())
            (home / "allow-remove").touch()
            self.assertEqual(removing.wait(timeout=5), 0)
            self.assertEqual(installing.wait(timeout=5), 0)
            self.assertFalse(cli.is_symlink())
            self.assertFalse(app.is_symlink())
