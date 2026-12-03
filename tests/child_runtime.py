"""Run release commands with the matrix interpreter and inspect captured diagnostics."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


def _split_windows_cmdline(command):
    """Inverse of subprocess.list2cmdline / CommandLineToArgvW for Windows command lines."""
    args = []
    i = 0
    n = len(command)
    while i < n:
        while i < n and command[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        buf = []
        in_quotes = False
        backslashes = 0
        while i < n:
            ch = command[i]
            if ch == "\\":
                backslashes += 1
                i += 1
            elif ch == '"':
                buf.append("\\" * (backslashes // 2))
                if backslashes % 2:
                    buf.append('"')
                else:
                    in_quotes = not in_quotes
                backslashes = 0
                i += 1
            elif ch in (" ", "\t") and not in_quotes:
                if backslashes:
                    buf.append("\\" * backslashes)
                    backslashes = 0
                break
            else:
                if backslashes:
                    buf.append("\\" * backslashes)
                    backslashes = 0
                buf.append(ch)
                i += 1
        if backslashes:
            buf.append("\\" * backslashes)
        args.append("".join(buf))
    return args


def split_shell_command(command):
    if os.name == "nt":
        return _split_windows_cmdline(command)
    return shlex.split(command)


def child_environment(home):
    """Manifest commands invoke python3 by name. Pin it even inside a virtualenv."""
    home = Path(home)
    bin_dir = home / "test-bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    if os.name == "nt":
        launcher = bin_dir / "python3.cmd"
        launcher.write_text(
            '@echo off\r\n"' + sys.executable + '" -B -W default %*\r\n',
            encoding="utf-8",
        )
        env = {
            k: os.environ[k]
            for k in (
                "SYSTEMROOT",
                "SystemRoot",
                "WINDIR",
                "COMSPEC",
                "ComSpec",
                "PATHEXT",
                "SYSTEMDRIVE",
                "SystemDrive",
                "NUMBER_OF_PROCESSORS",
                "PROCESSOR_ARCHITECTURE",
            )
            if k in os.environ
        }
        env.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        path_entries = [str(bin_dir)]
        if os.environ.get("PATH"):
            path_entries.append(os.environ["PATH"])
        if os.defpath:
            path_entries.append(os.defpath)
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "TMPDIR": str(home),
                "TEMP": str(home),
                "TMP": str(home),
                "PATH": os.pathsep.join(path_entries),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONWARNINGS": "default",
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        return env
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
    if os.name == "nt":
        if kwargs.get("text") and "encoding" not in kwargs:
            kwargs["encoding"] = "utf-8"
        if (
            not kwargs.get("shell")
            and isinstance(command, (list, tuple))
            and command
            and command[0] == "python3"
        ):
            command = [sys.executable, "-B", "-W", "default", *command[1:]]
    proc = subprocess.run(command, **kwargs)
    assert_clean_stderr(proc.stderr)
    if check:
        proc.check_returncode()
    return proc
