"""Exercise maintenance commands with an isolated Compose stand-in."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="Linux operator scripts")


@pytest.fixture
def operator(tmp_path: Path) -> Path:
    work = tmp_path / "checkout"
    work.mkdir()
    (tmp_path / "backups").mkdir()
    docker = work / "docker"
    docker.write_text("""#!/bin/sh
echo "$*" >> commands
case "$*" in
    *"volume inspect"*) exit 1 ;;
    *"psql"*) cat > query.sql; echo "$DRAINED"; exit "$DB_EXIT" ;;
    *"pg_dump"*) echo dummy ;;
    *"pg_restore"*|*" -xzf "*) cat >/dev/null ;;
    *" -czf "*) echo archive ;;
esac
""")
    docker.chmod(0o700)
    return work


def invoke(
    operator: Path,
    script: str,
    *args: str,
    drained: str = "t",
    db_exit: str = "0",
    mode: str = "mock",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPTS / script), *args],
        cwd=operator,
        env={
            "PATH": f"{operator}{os.pathsep}/usr/bin:/bin:/sbin",
            "REPOSCOPE_SECRETS_DIR": "/unused",
            "REPOSCOPE_DOMAIN": "example.invalid",
            "REPOSCOPE_APP_IMAGE": "local",
            "CADDY_IMAGE": "local",
            "DRAINED": drained,
            "DB_EXIT": db_exit,
            "PROVIDER_MODE": mode,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize(("drained", "exit_code"), [("f", "0"), ("t", "1"), ("", "0")])
def test_undrained_or_unverified_backup_resumes_without_dump(
    operator: Path, drained: str, exit_code: str
) -> None:
    folder = operator.parent / "backups"
    result = invoke(operator, "backup.sh", str(folder), drained=drained, db_exit=exit_code)
    log = (operator / "commands").read_text()
    assert result.returncode != 0
    assert log.index("stop proxy") < log.index("psql") < log.index("up -d api")
    assert "pg_dump" not in log
    assert not list(folder.iterdir())


@pytest.mark.parametrize("drained", ["t", "f"])
def test_restore_checks_legacy_backup_before_starting_workers(operator: Path, drained: str) -> None:
    folder = operator.parent / "backups"
    result = invoke(operator, "backup.sh", str(folder))
    assert result.returncode == 0, result.stderr
    (backup,) = folder.iterdir()
    assert (backup / "SHA256SUMS").is_file()
    result = invoke(operator, "restore.sh", "reposcope-restore-test", str(backup), drained=drained)
    log = (operator / "commands").read_text()
    assert log.index("psql") < log.index("pg_dump") < log.index("pg_restore") < log.rindex("psql")
    assert (result.returncode == 0) == (drained == "t")
    assert ("up -d redis nats api indexer agent" in log) == (drained == "t")
    assert (operator / "query.sql").read_bytes() == (SCRIPTS / "drained.sql").read_bytes()


@pytest.mark.parametrize("mode", ["mock", "openai"])
def test_mount_probe_uses_service_users_without_starting_dependencies(
    operator: Path, mode: str
) -> None:
    result = invoke(operator, "check_secret_mounts.sh", mode=mode)
    assert result.returncode == 0, result.stderr
    calls = [
        line
        for line in (operator / "commands").read_text().splitlines()
        if line.startswith("compose ")
    ]
    assert len(calls) == 5
    for service in ("postgres", "migrate", "api", "indexer", "agent"):
        assert any(f"--entrypoint /bin/sh {service} " in call for call in calls)
    assert all("--no-deps" in call and "--user" not in call for call in calls)
    assert all(("production.live.yaml" in call) == (mode == "openai") for call in calls)
