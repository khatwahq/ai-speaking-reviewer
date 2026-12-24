"""The server scripts, run for real with a stand-in `docker` on the PATH."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).parents[1] / "deploy"

DOCKER = """#!/usr/bin/env bash
case "$*" in
  *pg_dump*) echo DUMP; exit "${FAKE_DUMP_EXIT:-0}" ;;
  *pg_restore*) cat > /dev/null; exit "${FAKE_CHECK_EXIT:-0}" ;;
  *" run "*) echo "$*" >> "$FAKE_LOG" ;;
esac
"""


@pytest.fixture
def server(tmp_path):
    shutil.copytree(DEPLOY, tmp_path / "ai/deploy", ignore=shutil.ignore_patterns(".env"))
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin/docker"
    docker.write_text(DOCKER)
    docker.chmod(0o755)
    return tmp_path


def _bash(server, *args, **env):
    path = f"{server / 'bin'}:{os.environ['PATH']}"
    full = {**os.environ, "PATH": path, "FAKE_LOG": str(server / "log"), **env}
    cmd = [shutil.which("bash"), *args]
    return subprocess.run(cmd, cwd=server, env=full, capture_output=True, text=True, check=False)  # noqa: S603  (our own scripts)


def test_backup_to_a_relative_directory_lands_where_the_caller_is(server):
    done = _bash(server, "ai/deploy/backup.sh", "backups")
    assert done.returncode == 0, done.stderr
    dumps = list((server / "backups/db").iterdir())
    assert [d.suffix for d in dumps] == [".dump"] and dumps[0].read_text() == "DUMP\n"
    assert not (server / "ai/deploy/backups").exists()
    assert f"{(server / 'backups/audio').resolve()}:/backup" in (server / "log").read_text()
    assert (server / "backups/db").stat().st_mode & 0o077 == 0  # nobody else can read the backups


@pytest.mark.parametrize("failure", ["FAKE_DUMP_EXIT", "FAKE_CHECK_EXIT"])
def test_a_failed_dump_is_never_reported_as_a_backup(server, failure):
    done = _bash(server, "ai/deploy/backup.sh", "backups", **{failure: "1"})
    assert done.returncode != 0 and "backup ok" not in done.stdout
    assert not list((server / "backups/db").glob("*.dump"))


def test_backup_needs_a_directory(server):
    assert _bash(server, "ai/deploy/backup.sh").returncode != 0


def test_init_env_fills_random_secrets_once_and_prints_none(server):
    first = _bash(server, "ai/deploy/init-env.sh")
    assert first.returncode == 0, first.stderr
    env = server / "ai/deploy/.env"
    values = dict(line.split("=", 1) for line in env.read_text().splitlines() if line and not line.startswith("#"))
    secrets = [values[k] for k in ("POSTGRES_PASSWORD", "AISR_ADMIN_KEY", "AISR_KEY_PEPPER")]
    assert len(set(secrets)) == 3 and all(len(s) == 64 for s in secrets)
    assert not any(s in first.stdout + first.stderr for s in secrets)
    assert env.stat().st_mode & 0o777 == 0o600
    before = env.read_text()
    assert _bash(server, "ai/deploy/init-env.sh").returncode != 0 and env.read_text() == before
