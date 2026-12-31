"""Tests für debian/init.d/fetchbridge und entrypoint.sh mit einem Ersatzprogramm."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(
    os.geteuid() != 0 or not shutil.which("start-stop-daemon") or not Path("/lib/lsb/init-functions").exists(),
    reason="braucht root, start-stop-daemon und lsb-base",
)
class TestInitScript:
    @pytest.fixture
    def init(self, tmp_path):
        """Init-Skript mit umgebogenen Pfaden, startet ein schlafendes Python-Skript."""
        daemon = tmp_path / "fake-daemon"
        daemon.write_text("#!/usr/bin/python3\nimport time\ntime.sleep(60)\n")
        daemon.chmod(0o755)
        script = tmp_path / "init"
        text = (REPO_ROOT / "debian/init.d/fetchbridge").read_text(encoding="utf-8")
        text = text.replace("DAEMON=/usr/bin/fetchbridge", f"DAEMON={daemon}")
        text = text.replace("/run/$NAME", f"{tmp_path}/run-$NAME").replace("RUN_AS=fetchbridge", "RUN_AS=root")
        script.write_text(text, encoding="utf-8")

        def pids():
            out = subprocess.run(["pgrep", "-f", str(daemon)], capture_output=True, text=True, check=False).stdout
            return out.split()

        def run(action):
            result = subprocess.run(["sh", str(script), action], capture_output=True, text=True, check=False)
            time.sleep(0.3)
            return result.returncode

        run.pids = pids
        yield run
        for pid in pids():
            os.kill(int(pid), 9)

    def test_second_start_does_not_start_a_second_daemon(self, init):
        assert init("start") == 0
        first = init.pids()
        assert len(first) == 1

        assert init("start") == 0

        assert init.pids() == first

    def test_restart_starts_a_stopped_service(self, init):
        assert init("restart") == 0
        assert len(init.pids()) == 1

    def test_stop_ends_the_daemon_and_is_repeatable(self, init):
        init("start")
        assert init("stop") == 0
        assert init.pids() == []
        assert init("stop") == 0


@pytest.mark.parametrize("args, expected", [
    (["-v"], "-v"), (["--healthcheck"], "--healthcheck"), ([], "-D"),
])
def test_entrypoint_passes_options_to_fetchbridge(tmp_path, args, expected):
    """README nennt -v: im Container endete das mit "exec: -v: not found"."""
    fake = tmp_path / "fetchbridge"
    fake.write_text('#!/bin/sh\necho "ARGS:$*"\n')
    fake.chmod(0o755)

    result = subprocess.run(
        ["sh", str(REPO_ROOT / "entrypoint.sh"), *args], capture_output=True, text=True, check=False,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"})

    assert f"ARGS:{expected}" in result.stdout, result.stderr
