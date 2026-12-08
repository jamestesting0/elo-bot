"""Startup lines read outside this repository.

Helio's release service confirms a production restart from the elobot journal: the updater's `[git]` line names
the commit that started, then `Logged in as` and the bot's ID follow from `on_start`. Changing these lines breaks
that confirmation, so change the release service (helio-superagent, scripts/helio_release_service.py) with them.
"""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from elo_bot.app import events

# The release service's pattern for the commit the updater started.
STARTED = re.compile(r"\[git\] (?:Already up to date at ([0-9a-f]{7,40})|Updated [0-9a-f]{7,40} -> ([0-9a-f]{7,40}))")


class StartupLogContract(unittest.IsolatedAsyncioTestCase):
    async def test_startup_prints_logged_in_as_then_the_bot_id(self):
        bot = MagicMock(user=SimpleNamespace(username="Elo Bot", id=1212767017917218876))
        out = io.StringIO()
        with patch.object(events.runtime, "bot", bot, create=True), redirect_stdout(out):
            await events.on_start.callback()
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "Logged in as")
        self.assertIn("1212767017917218876", lines[1:3])


@unittest.skipUnless(all(shutil.which(command) for command in ("bash", "timeout", "sha256sum", "awk")),
                     "Requires the Oracle Linux updater's shell tools")
class UpdaterLogContract(unittest.TestCase):
    def started(self, before: str, after: str) -> str:
        """The commit the updater reports starting, when the fetched branch moves the checkout from `before` to `after`."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = Path("oracle-cloud-init.sh").read_text()
            updater = source.split("<<'ELOBOT_UPDATE'\n", 1)[1].split("\nELOBOT_UPDATE", 1)[0]
            updater = updater.replace("/opt/elobot", directory)
            updater = updater.replace("/etc/elobot/github-token", str(root / "absent-token"))
            updater = updater.replace('"${APP_DIR}/.venv/bin/python"', f'"{sys.executable}"')
            (root / "config.json").write_text(json.dumps({
                "repository_url": "https://example.invalid/elo-bot.git", "repository_branch": "main",
                "repository_username": "elobot", "update_on_start": True,
            }))
            (root / ".git").mkdir()
            (root / ".venv").mkdir()
            requirements = b"test-only==1\n"
            (root / "requirements.txt").write_bytes(requirements)
            (root / ".venv/.requirements.sha256").write_text(hashlib.sha256(requirements).hexdigest() + "\n")
            (root / "head").write_text(before)
            mocks = root / "bin"
            mocks.mkdir()
            (mocks / "id").write_text("#!/bin/bash\necho elobot\n")
            # The fake checkout's HEAD lives in a file; merging the fetched branch moves it to `after`.
            (mocks / "git").write_text(f"""#!/bin/bash
case "$3" in
    rev-parse) cat "{root / 'head'}" ;;
    merge) printf '%s' "{after}" > "{root / 'head'}" ;;
    remote|fetch|show-ref|checkout) exit 0 ;;
    *) exit 80 ;;
esac
""")
            for executable in mocks.iterdir():
                executable.chmod(0o755)
            result = subprocess.run(["bash", "-c", updater], check=False, capture_output=True, text=True, timeout=6,
                                    env={**os.environ, "PATH": f"{mocks}{os.pathsep}{os.environ['PATH']}"})
            self.assertEqual(result.returncode, 0, result.stderr)
            found = STARTED.search(result.stdout)
            self.assertIsNotNone(found, result.stdout)
            return found.group(1) or found.group(2)

    def test_the_updater_names_the_commit_it_starts(self):
        self.assertEqual(self.started("abc1234", "abc1234"), "abc1234")
        self.assertEqual(self.started("abc1234", "def5678"), "def5678")
