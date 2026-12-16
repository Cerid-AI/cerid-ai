# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""CERID_DATA_ROOT: compose binds, the shared shell helper, and move-data-root.sh.

Runs without docker. The move script is driven against a throwaway repo tree with
``docker``, ``mount``, ``curl`` and ``start-cerid.sh`` replaced by stubs on PATH.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
STORES = ("chroma", "neo4j", "redis")
ROOT_DEFAULT = "./stacks/infrastructure/data"
INFRA_DEFAULT = "./data"


# ── compose binds ────────────────────────────────────────────────────────────

def _binds(compose: Path) -> list[tuple[str, str, str]]:
    doc = yaml.safe_load(compose.read_text())
    out = []
    for svc, body in (doc.get("services") or {}).items():
        for vol in body.get("volumes") or []:
            if isinstance(vol, str):
                # The host side may itself hold ':' (the ${VAR:-default} form), so
                # split at the store directory rather than at the first colon.
                m = re.match(r"^(.+?/(?:chroma|neo4j|redis)):(.+)$", vol) or re.match(r"^([^:]+):(.+)$", vol)
                if m:
                    out.append((svc, m.group(1), m.group(2)))
    return out


def _data_binds(compose: Path, default: str) -> list[tuple[str, str, str]]:
    """Binds whose host side is a store directory (not logs, not named volumes)."""
    found = []
    for svc, host, target in _binds(compose):
        if any(host.rstrip("/").endswith(f"/{s}") for s in STORES) and (
            "data" in host
        ):
            found.append((svc, host, target))
    return found


def test_root_compose_data_binds_use_the_variable():
    binds = _data_binds(REPO_ROOT / "docker-compose.yml", ROOT_DEFAULT)
    assert len(binds) == 5, binds
    targets = sorted(t for _, _, t in binds)
    assert targets == sorted(["/data", "/data", "/data", "/neo4j-data:ro", "/chroma-data:ro"])
    for _svc, host, _t in binds:
        store = host.rsplit("/", 1)[1]
        assert host == "${CERID_DATA_ROOT:-%s}/%s" % (ROOT_DEFAULT, store), host


def test_infra_compose_data_binds_use_the_variable():
    binds = _data_binds(REPO_ROOT / "stacks/infrastructure/docker-compose.yml", INFRA_DEFAULT)
    assert sorted(h.rsplit("/", 1)[1] for _, h, _ in binds) == sorted(STORES)
    for _svc, host, _t in binds:
        store = host.rsplit("/", 1)[1]
        assert host == "${CERID_DATA_ROOT:-%s}/%s" % (INFRA_DEFAULT, store), host


def test_infra_default_resolves_to_the_same_directory_as_the_root_default():
    root = (REPO_ROOT / ROOT_DEFAULT).resolve()
    infra = (REPO_ROOT / "stacks/infrastructure" / INFRA_DEFAULT).resolve()
    assert root == infra


# ── shared helper ────────────────────────────────────────────────────────────

def _lib(expr: str, env: dict[str, str] | None = None, root: Path = REPO_ROOT):
    e = {k: v for k, v in os.environ.items() if k != "CERID_DATA_ROOT"}
    e.update(env or {})
    script = f'source "{REPO_ROOT}/scripts/lib/data-root.sh"; {expr}'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=e)


def test_helper_default_when_unset(tmp_path):
    r = _lib(f'cerid_data_root "{tmp_path}" "{tmp_path}/.env"')
    assert r.stdout.strip() == f"{tmp_path}/stacks/infrastructure/data"
    assert _lib(f'cerid_data_root_check "{tmp_path}" "{tmp_path}/.env"').returncode == 0


def test_helper_reads_only_the_one_line_from_env_file(tmp_path):
    (tmp_path / ".env").write_text("SECRET=hunter2\nCERID_DATA_ROOT=/somewhere/else\n")
    r = _lib(f'cerid_data_root "{tmp_path}" "{tmp_path}/.env"')
    assert r.stdout.strip() == "/somewhere/else"
    assert "hunter2" not in r.stdout + r.stderr


def test_helper_environment_wins_over_env_file(tmp_path):
    (tmp_path / ".env").write_text("CERID_DATA_ROOT=/from/file\n")
    r = _lib(f'cerid_data_root "{tmp_path}" "{tmp_path}/.env"', {"CERID_DATA_ROOT": "/from/env"})
    assert r.stdout.strip() == "/from/env"


def test_check_fails_clearly_when_directory_missing(tmp_path):
    r = _lib(f'cerid_data_root_check "{tmp_path}" "{tmp_path}/.env"', {"CERID_DATA_ROOT": str(tmp_path / "nope")})
    assert r.returncode == 1
    assert "does not exist" in r.stdout


def test_check_fails_clearly_when_volume_missing(tmp_path):
    r = _lib(
        f'cerid_data_root_check "{tmp_path}" "{tmp_path}/.env"',
        {"CERID_DATA_ROOT": "/Volumes/NoSuchVolume-cerid-test/cerid-data"},
    )
    assert r.returncode == 1
    assert "not mounted" in r.stdout


def test_check_passes_when_directory_exists(tmp_path):
    r = _lib(f'cerid_data_root_check "{tmp_path}" "{tmp_path}/.env"', {"CERID_DATA_ROOT": str(tmp_path)})
    assert r.returncode == 0


# ── move-data-root.sh against stubs ──────────────────────────────────────────

DOCKER_STUB = """#!/bin/bash
echo "docker $*" >> "$STUB_DIR/calls.log"
case "$1" in
  inspect) f="$STUB_DIR/state/${@: -1}"; [ -f "$f" ] && cat "$f" || echo absent ;;
  stop) echo exited > "$STUB_DIR/state/${@: -1}" ;;
  unpause) echo running > "$STUB_DIR/state/$2" ;;
  run)
    for a in "$@"; do
      case "$a" in
        *:/vm-check:ro|*:/vm-check) wc -c < "${a%%:*}" | tr -d '[:space:]'; exit 0 ;;
      esac
    done
    exit 1
    ;;
  *) exit 0 ;;
esac
"""

MOUNT_STUB = """#!/bin/bash
[ -f "$STUB_DIR/mounted" ] && echo "/dev/disk9 on $(cat "$STUB_DIR/mounted") (apfs, local)"
exit 0
"""

CURL_STUB = """#!/bin/bash
out=""
while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
cat "$STUB_DIR/health_body" > "$out"
cat "$STUB_DIR/health_code"
"""

START_STUB = """#!/bin/bash
n=$(grep -c '^CERID_DATA_ROOT=' "$(dirname "$0")/../.env")
echo "start env_line=$n" >> "$STUB_DIR/calls.log"
for c in ai-companion-mcp ai-companion-chroma ai-companion-neo4j ai-companion-redis; do
  echo running > "$STUB_DIR/state/$c"
done
"""

ENV_BEFORE = "ALPHA=one\nSECRET_TOKEN=do-not-print\nCERID_PORT_MCP=8888\n"  # pragma: allowlist secret


def _health_body(probe: str) -> str:
    return json.dumps({"status": "healthy", "invariants": {"embedding_vector_space": {"status": probe}}})


@pytest.fixture
def rig(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts/lib").mkdir(parents=True)
    for rel in ("scripts/move-data-root.sh", "scripts/lib/data-root.sh"):
        shutil.copy(REPO_ROOT / rel, repo / rel)
    (repo / "scripts/start-cerid.sh").write_text(START_STUB)
    (repo / ".env").write_text(ENV_BEFORE)
    data = repo / "stacks/infrastructure/data"
    for s in STORES:
        (data / s / "sub").mkdir(parents=True)
        (data / s / "a.bin").write_bytes(os.urandom(2048))
        (data / s / "sub" / "b.bin").write_bytes(os.urandom(100))
        os.chmod(data / s / "a.bin", 0o640)
    work = tmp_path / "Work"
    work.mkdir()
    stub = tmp_path / "stub"
    (stub / "bin").mkdir(parents=True)
    (stub / "state").mkdir()
    for name, body in (("docker", DOCKER_STUB), ("mount", MOUNT_STUB), ("curl", CURL_STUB)):
        p = stub / "bin" / name
        p.write_text(body)
        p.chmod(0o755)
    (stub / "mounted").write_text(str(work))
    (stub / "health_code").write_text("200")
    (stub / "health_body").write_text(_health_body("ok"))
    for c in ("ai-companion-mcp", "ai-companion-chroma", "ai-companion-neo4j", "ai-companion-redis"):
        (stub / "state" / c).write_text("running")

    class Rig:
        pass

    r = Rig()
    r.repo, r.work, r.stub, r.data = repo, work, stub, data
    r.status = tmp_path / "status.json"

    def run(*args: str, env: dict[str, str] | None = None):
        e = {k: v for k, v in os.environ.items() if k != "CERID_DATA_ROOT"}
        e.update(
            PATH=f"{stub / 'bin'}:{os.environ['PATH']}",
            STUB_DIR=str(stub),
            CERID_MOVE_WORK_VOLUME=str(work),
            CERID_MOVE_WAIT_S="2",
            CERID_MOVE_POLL_S="1",
        )
        e.update(env or {})
        return subprocess.run(
            ["bash", str(repo / "scripts/move-data-root.sh"), "--status", str(r.status), *args],
            capture_output=True, text=True, env=e, cwd=tmp_path,
        )

    r.run = run
    r.calls = lambda: (stub / "calls.log").read_text() if (stub / "calls.log").exists() else ""
    r.doc = lambda: json.loads(r.status.read_text())
    return r


def test_unknown_argument_is_refused(rig):
    p = rig.run("--bogus")
    assert p.returncode == 2
    assert "unknown argument" in p.stderr
    assert rig.calls() == ""


def test_destination_other_than_work_cerid_data_is_refused(rig):
    p = rig.run("--dest", str(rig.work / "steward-data"))
    assert p.returncode == 1
    doc = rig.doc()
    assert doc["ok"] is False and doc["phase"] == "precondition"
    assert "destination must be exactly" in doc["error"]
    assert "stop" not in rig.calls()
    assert (rig.data / "chroma/a.bin").exists()


def test_refused_when_work_is_not_mounted(rig):
    (rig.stub / "mounted").unlink()
    p = rig.run()
    assert p.returncode == 1
    assert "not mounted" in rig.doc()["error"]
    assert "stop" not in rig.calls()
    assert not (rig.work / "cerid-data").exists()
    assert (rig.repo / ".env").read_text() == ENV_BEFORE


def test_refused_when_env_names_another_root(rig):
    with (rig.repo / ".env").open("a") as fh:
        fh.write("CERID_DATA_ROOT=/elsewhere\n")
    assert rig.run().returncode == 1
    assert "another root" in rig.doc()["error"]
    assert "stop" not in rig.calls()


def test_refused_when_environment_names_another_root(rig):
    assert rig.run(env={"CERID_DATA_ROOT": "/elsewhere"}).returncode == 1
    assert "another root" in rig.doc()["error"]


def test_refused_when_destination_store_not_empty(rig):
    (rig.work / "cerid-data/neo4j").mkdir(parents=True)
    (rig.work / "cerid-data/neo4j/stray").write_text("x")
    assert rig.run().returncode == 1
    assert "not empty" in rig.doc()["error"]
    assert "stop" not in rig.calls()
    assert (rig.work / "cerid-data/neo4j/stray").exists()


def test_refused_when_a_source_store_is_missing(rig):
    shutil.rmtree(rig.data / "redis")
    assert rig.run().returncode == 1
    assert "redis" in rig.doc()["error"]
    assert "stop" not in rig.calls()


def test_full_cutover(rig):
    p = rig.run()
    assert p.returncode == 0, p.stdout + p.stderr
    doc = rig.doc()
    assert doc["ok"] is True and doc["phase"] == "done"
    assert doc["old_copies_removed"] is True and doc["rolled_back"] is False
    assert doc["health"] == {"ok": True, "http_status": 200}
    assert doc["vector_space_probe"] == {"status": "ok", "ok": True}
    assert doc["env_line_added"] is True
    for s in STORES:
        st = doc["stores"][s]
        assert st["source_files"] == st["dest_files"] == 2
        assert st["source_bytes"] == st["dest_bytes"] == 2148
        assert st["match"] is True and st["old_copy_removed"] is True
        assert (rig.work / "cerid-data" / s / "a.bin").stat().st_mode & 0o777 == 0o640
        assert not (rig.data / s).exists()
    env = (rig.repo / ".env").read_text()
    assert env == ENV_BEFORE + f"CERID_DATA_ROOT={rig.work}/cerid-data\n"
    assert "do-not-print" not in p.stdout + p.stderr
    calls = rig.calls().splitlines()
    stops = [i for i, c in enumerate(calls) if c.startswith("docker stop")]
    assert len(stops) == 4
    assert max(stops) < calls.index("start env_line=1")


def test_vm_that_cannot_see_the_copy_rolls_back_before_the_new_root(rig):
    docker = rig.stub / "bin/docker"
    stub_line = """*:/vm-check:ro|*:/vm-check) wc -c < "${a%%:*}" | tr -d '[:space:]'; exit 0 ;;"""
    assert stub_line in docker.read_text()
    docker.write_text(docker.read_text().replace(stub_line, "*:/vm-check:ro|*:/vm-check) echo 1; exit 0 ;;"))
    assert rig.run().returncode == 1
    doc = rig.doc()
    assert doc["rolled_back"] is True and doc["rollback_ok"] is True
    assert "cannot see" in doc["error"]
    assert (rig.repo / ".env").read_text() == ENV_BEFORE
    assert (rig.data / "chroma/a.bin").exists()
    assert (rig.work / "cerid-data/chroma/a.bin").exists()
    assert [c for c in rig.calls().splitlines() if c.startswith("start")] == ["start env_line=0"]


def test_probe_mismatch_rolls_back_and_keeps_both_copies(rig):
    (rig.stub / "health_body").write_text(_health_body("mismatch"))
    p = rig.run()
    assert p.returncode == 1
    doc = rig.doc()
    assert doc["ok"] is False and doc["rolled_back"] is True and doc["rollback_ok"] is True
    assert doc["old_copies_removed"] is False
    assert (rig.repo / ".env").read_text() == ENV_BEFORE
    for s in STORES:
        assert (rig.data / s / "a.bin").exists()
        assert (rig.work / "cerid-data" / s / "a.bin").exists()
    # started on the new root, then again on the old one with the line gone
    assert [c for c in rig.calls().splitlines() if c.startswith("start")] == [
        "start env_line=1", "start env_line=0",
    ]


def test_health_timeout_rolls_back(rig):
    (rig.stub / "health_code").write_text("503")
    (rig.stub / "health_body").write_text(_health_body("pending"))
    assert rig.run().returncode == 1
    doc = rig.doc()
    assert doc["rolled_back"] is True and doc["health"]["ok"] is False
    assert (rig.repo / ".env").read_text() == ENV_BEFORE
    assert (rig.data / "neo4j/a.bin").exists()


def test_container_that_will_not_stop_rolls_back_before_any_copy(rig):
    docker = rig.stub / "bin/docker"
    docker.write_text(
        DOCKER_STUB.replace('stop) echo exited > "$STUB_DIR/state/${@: -1}" ;;', "stop) true ;;")
    )
    assert "stop) true ;;" in docker.read_text()
    assert rig.run().returncode == 1
    doc = rig.doc()
    assert doc["rolled_back"] is True and "did not stop" in doc["error"]
    assert not (rig.work / "cerid-data/chroma").exists()


def test_scripts_parse():
    for rel in (
        "scripts/move-data-root.sh", "scripts/lib/data-root.sh", "scripts/start-cerid.sh",
        "scripts/validate-env.sh", "scripts/backup-kb.sh", "scripts/cerid-backup.sh",
        "scripts/restore-kb.sh",
    ):
        assert subprocess.run(["bash", "-n", str(REPO_ROOT / rel)]).returncode == 0, rel
