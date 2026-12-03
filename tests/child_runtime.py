"""Run release commands with the matrix interpreter and inspect captured diagnostics."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


def child_environment(home):
    """Manifest commands invoke python3 by name. Pin it even inside a virtualenv."""
    home = Path(home)
    bin_dir = home / "test-bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    launcher = bin_dir / "python3"
    launcher.write_text(
        "#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' -B -W default "$@"\n'
    )
    launcher.chmod(0o700)
    return {
        "HOME": str(home),
        "TMPDIR": str(home),
        "PATH": os.pathsep.join((str(bin_dir), os.defpath)),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONWARNINGS": "default",
    }


def assert_clean_stderr(stderr):
    """Expected command errors are allowed, Python diagnostics must remain visible."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    if stderr is None:
        raise AssertionError("child stderr was not captured")
    if re.search(r"\b\w*Warning\b", stderr):
        raise AssertionError("child emitted a Python Warning:\n" + stderr)


def run_child(command, **kwargs):
    check = kwargs.pop("check", False)
    proc = subprocess.run(command, **kwargs)
    assert_clean_stderr(proc.stderr)
    if check:
        proc.check_returncode()
    return proc
