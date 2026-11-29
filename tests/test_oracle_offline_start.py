import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(all(shutil.which(command) for command in ("bash", "timeout", "sha256sum", "awk")),
                     "Requires the Oracle Linux updater's shell tools")
class TestOracleOfflineStart(unittest.TestCase):
    def run_updater(self, *, stamp: bool, status: str = "", status_error: bool = False, branch: str = "main"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = Path("oracle-cloud-init.sh").read_text()
            updater = source.split("<<'ELOBOT_UPDATE'\n", 1)[1].split("\nELOBOT_UPDATE", 1)[0]
            updater = updater.replace('/opt/elobot', directory)
            updater = updater.replace('/etc/elobot/github-token', str(root / "absent-token"))
            updater = updater.replace('"${APP_DIR}/.venv/bin/python"', f'"{sys.executable}"')
            (root / "config.json").write_text(json.dumps({
                "repository_url": "https://example.invalid/elo-bot.git", "repository_branch": "main",
                "repository_username": "elobot", "update_on_start": True,
            }))
            (root / ".git").mkdir()
            (root / ".venv").mkdir()
            requirements = b"test-only==1\n"
            (root / "requirements.txt").write_bytes(requirements)
            if stamp:
                (root / ".venv/.requirements.sha256").write_text(hashlib.sha256(requirements).hexdigest() + "\n")
            mocks = root / "bin"
            mocks.mkdir()
            (mocks / "id").write_text("#!/bin/bash\necho elobot\n")
            (mocks / "git").write_text(f"""#!/bin/bash
printf '%s\\n' "$*" >> "{root / 'git.log'}"
case "$3" in
    rev-parse) echo fake-commit ;;
    remote) exit 0 ;;
    fetch) exit 1 ;;
    symbolic-ref) echo {branch} ;;
    status) printf "%s" "{status}"; exit {int(status_error)} ;;
    *) exit 80 ;;
esac
""")
            for executable in mocks.iterdir():
                executable.chmod(0o755)
            result = subprocess.run(["bash", "-c", updater], check=False, capture_output=True, text=True,
                                    timeout=6, env={**os.environ, "PATH": f"{mocks}{os.pathsep}{os.environ['PATH']}"})
            calls = (root / "git.log").read_text()
            self.assertIn("fetch --prune origin main", calls)
            self.assertNotIn("checkout --quiet", calls)
            self.assertNotIn("merge --ff-only", calls)
            return result

    def test_fetch_failure_keeps_clean_stamped_checkout(self):
        result = self.run_updater(stamp=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("starting existing checkout fake-commit", result.stderr)

    def test_fetch_failure_does_not_fall_back_to_unchecked_code_or_dependencies(self):
        for options in ({"stamp": False}, {"stamp": True, "status": " M main.py"},
                        {"stamp": True, "status": "?? elo_bot/local.py"}, {"stamp": True, "status_error": True},
                        {"stamp": True, "branch": "beta"}):
            with self.subTest(options=options):
                result = self.run_updater(**options)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("no verified local checkout", result.stderr)
