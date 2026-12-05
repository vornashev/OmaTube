from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "uninstall.sh"


class UninstallTests(unittest.TestCase):
    def test_purge_removes_only_plugin_data(self):
        for custom in (False, True):
            with self.subTest(custom=custom), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                roots = [home / ".local/share", home / ".config"]
                env = {"HOME": directory, "XDG_RUNTIME_DIR": directory, "XDG_DATA_HOME": "", "XDG_CONFIG_HOME": ""}
                if custom:
                    roots += [home / "custom data", home / "custom config"]
                    env.update(XDG_DATA_HOME=str(roots[2]), XDG_CONFIG_HOME=str(roots[3]))
                for root in roots:
                    (root / "omatube").mkdir(parents=True)
                    (root / "omatube/private").touch()
                    (root / "neighbor").touch()
                apps = [root / "omatube/app" for root in roots[::2]]
                for app in apps:
                    app.mkdir()

                def uninstall(*args):
                    # Isolate the installer from the real desktop session.
                    return subprocess.run(
                        ["bash", "-c", 'omarchy() { :; }; source "$0" "$@"', str(SCRIPT), *args],
                        cwd=home, env=env, capture_output=True, text=True,
                    ).returncode

                self.assertEqual(uninstall("--purge", "unexpected"), 2)
                self.assertTrue(all(app.exists() for app in apps))
                self.assertEqual(uninstall(), 0)
                self.assertTrue(all(not app.exists() for app in apps))
                self.assertTrue(all((root / "omatube/private").exists() for root in roots))
                self.assertEqual(uninstall("--purge"), 0)
                self.assertTrue(all(not (root / "omatube").exists() for root in roots))
                self.assertTrue(all((root / "neighbor").exists() for root in roots))
