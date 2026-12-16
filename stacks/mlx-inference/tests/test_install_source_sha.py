# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""install.sh stamps the checkout sha into the install directory.

The script's ``--home`` override is the install directory. A full run also
builds a venv and execs install.py, which loads a launchd agent, so these
tests put a stub ``uv`` first on ``PATH``. The stub satisfies the venv and
package steps and exits before install.py. A stub ``uname`` reports an
Apple-silicon Mac, so the stamp is tested on the Linux CI runner too. Nothing
here touches ``~/.local/share/cerid-mlx``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
NOTE = "install.sh: not a git checkout; SOURCE_SHA not written"

_UV = """#!/bin/sh
if [ "$1" = "venv" ]; then
  dest=
  for arg in "$@"; do dest=$arg; done
  mkdir -p "$dest/bin"
  printf '%s\\n' '#!/bin/sh' 'exit 0' > "$dest/bin/python"
  chmod 755 "$dest/bin/python"
fi
exit 0
"""

_UNAME = """#!/bin/sh
case "$1" in
  -s) echo Darwin ;;
  -m) echo arm64 ;;
  *) exec /usr/bin/uname "$@" ;;
esac
"""


def _stub_uv(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, body in (("uv", _UV), ("uname", _UNAME)):
        stub = directory / name
        stub.write_text(body)
        stub.chmod(0o755)


def _run(script: Path, home: Path, stub_dir: Path, ceiling: Path) -> subprocess.CompletedProcess[str]:
    """Run install.sh with ``--home`` from a directory that is not a checkout.

    ``GIT_CEILING_DIRECTORIES`` stops ``git`` from walking out of ``ceiling``
    into this worktree. The sha has to come from the checkout that holds the
    script, not from the caller's current directory.
    """
    git = shutil.which("git")
    assert git is not None
    path = os.pathsep.join((str(stub_dir), str(Path(git).parent), "/usr/bin", "/bin"))
    env = os.environ.copy()
    env["PATH"] = path
    env.pop("CERID_MLX_HOME", None)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
    old = os.umask(0o077)
    try:
        return subprocess.run(
            [str(script), "--home", str(home)],
            cwd=ceiling,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        os.umask(old)


def test_install_writes_head_sha_mode_0644(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _stub_uv(tmp_path / "stubs")
    result = _run(STACK / "install.sh", home, tmp_path / "stubs", tmp_path)
    assert result.returncode == 0, result.stderr
    stamp = home / "SOURCE_SHA"
    assert stamp.is_file()
    expected = subprocess.check_output(["git", "-C", str(STACK), "rev-parse", "HEAD"], text=True)
    assert stamp.read_text() == expected
    assert (stamp.stat().st_mode & 0o777) == 0o644


def test_install_outside_git_checkout_writes_nothing(tmp_path: Path) -> None:
    copied = tmp_path / "stack"
    shutil.copytree(STACK, copied, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"))
    home = tmp_path / "home"
    _stub_uv(tmp_path / "stubs")
    result = _run(copied / "install.sh", home, tmp_path / "stubs", tmp_path)
    assert result.returncode == 0, result.stderr
    assert not (home / "SOURCE_SHA").exists()
    assert NOTE in result.stderr
