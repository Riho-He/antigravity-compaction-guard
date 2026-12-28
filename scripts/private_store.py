"""Private files. POSIX uses descriptor-relative no-follow I/O and flock; Windows uses reparse checks and msvcrt."""

import contextlib
import errno
import os
import re
import stat
import sys
import time
import threading

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

import policy

_WIN_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_WIN_RETRY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", -1)})
_WIN_SHARING_WINERRORS = frozenset({5, 32, 33})


class UnsafePath(PermissionError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def is_permission_denied(exc):
    """True only for OS/sandbox EPERM or EACCES, never for UnsafePath policy checks."""
    return (
        isinstance(exc, OSError)
        and not isinstance(exc, UnsafePath)
        and exc.errno in (errno.EPERM, errno.EACCES)
    )


class Oversized(ValueError):
    pass


def _absolute(path):
    path = os.path.abspath(os.fspath(path))
    # On macOS the system-owned /tmp and /var aliases precede the private store.
    if sys.platform == "darwin":
        for alias in ("/tmp", "/var"):
            if path == alias or path.startswith(alias + "/"):
                return os.path.realpath(alias) + path[len(alias) :]
    return path


def _private(st, directory=False):
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)):
        raise UnsafePath("not_directory" if directory else "not_regular")
    if st.st_uid != os.getuid():
        raise UnsafePath("wrong_owner")
    if st.st_mode & 0o077:
        raise UnsafePath("insecure_permissions")


def _is_win_retryable(exc):
    return (
        isinstance(exc, (BlockingIOError, PermissionError))
        or exc.errno in _WIN_RETRY_ERRNOS
        or getattr(exc, "winerror", None) in _WIN_SHARING_WINERRORS
    )


def _windows_is_reparse_or_link(path, st=None):
    if os.path.islink(path):
        return True
    if st is None:
        st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _WIN_REPARSE_ATTR
    )


def _windows_verify_dir(path, *, create=False):
    path = _absolute(path)
    drive, tail = os.path.splitdrive(path)
    base = (drive + os.sep) if drive else os.sep
    parts = [part for part in tail.replace("\\", "/").split("/") if part]
    if not parts:
        st = os.lstat(base)
        if _windows_is_reparse_or_link(base, st):
            raise UnsafePath("symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafePath("not_directory")
        return path
    current = base
    for name in parts:
        current = os.path.join(current, name)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(current, mode=0o700)
            except FileExistsError:
                pass
            st = os.lstat(current)
        if _windows_is_reparse_or_link(current, st):
            raise UnsafePath("symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafePath("not_directory")
    return path


def _windows_open_file(parent_dir, name, flags):
    if (
        not name
        or name in (".", "..")
        or os.sep in name
        or (os.altsep and os.altsep in name)
        or "/" in name
        or "\\" in name
    ):
        raise UnsafePath("invalid_name")
    full = os.path.join(parent_dir, name)
    try:
        lst = os.lstat(full)
    except FileNotFoundError:
        if not (flags & os.O_CREAT):
            raise
    else:
        if _windows_is_reparse_or_link(full, lst):
            raise UnsafePath("symlink")
        if not stat.S_ISREG(lst.st_mode):
            raise UnsafePath("not_regular")
    fd = os.open(full, flags | getattr(os, "O_BINARY", 0), 0o600)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise UnsafePath("not_regular")
        after = os.lstat(full)
        if _windows_is_reparse_or_link(full, after):
            raise UnsafePath("symlink")
        if not os.path.samestat(fst, after):
            raise UnsafePath("file_changed")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _windows_replace(src, dst):
    for attempt in range(20):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_win_retryable(exc) or attempt == 19:
                raise
            time.sleep(0.005 * min(attempt + 1, 5))


def _windows_unlink(path):
    for attempt in range(15):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            raise
        except OSError as exc:
            if not _is_win_retryable(exc) or attempt == 14:
                raise
            time.sleep(0.005 * min(attempt + 1, 4))


@contextlib.contextmanager
def directory_fd(path, *, create=False, inspect_root=False):
    if os.name == "nt":
        if msvcrt is None:
            raise OSError("Private files require msvcrt locking on Windows")
        yield _windows_verify_dir(path, create=create)
        return
    if fcntl is None or not hasattr(os, "O_NOFOLLOW"):
        raise OSError("Private files require POSIX directory descriptors and flock")
    path = _absolute(path)
    root = _absolute(policy.default_anchor_root())
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    current = ""
    try:
        for name in path.split("/"):
            if not name:
                continue
            current += "/" + name
            try:
                nxt = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                nxt = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
            if inspect_root and current == path == root:
                continue
            if current == path or current == root or current.startswith(root + "/"):
                _private(os.fstat(fd), directory=True)
        yield fd
    finally:
        os.close(fd)


def ensure_private_dir(path):
    with directory_fd(path, create=True):
        pass
    return path


def _open_file(parent, name, flags):
    # macOS APFS 併發建立新檔時 O_CREAT | O_NOFOLLOW 可能短暫回傳 ENOENT，僅對建立旗標做有界重試。
    for attempt in range(5):
        try:
            fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
            break
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise UnsafePath("symlink") from None
            if exc.errno == errno.ENOENT and (flags & os.O_CREAT) and attempt < 4:
                continue
            raise
    try:
        _private(os.fstat(fd))
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_private_append(parent, name):
    """Open a private regular file relative to a verified directory."""
    open_fn = _windows_open_file if os.name == "nt" else _open_file
    return open_fn(parent, name, os.O_APPEND | os.O_WRONLY | os.O_CREAT)


def replace_private_in_dir(parent, src_name, dst_name):
    """Atomically replace dst_name with src_name inside a verified directory."""
    if os.name == "nt":
        src = os.path.join(parent, src_name)
        dst = os.path.join(parent, dst_name)
        try:
            st = os.lstat(dst)
        except FileNotFoundError:
            pass
        else:
            if _windows_is_reparse_or_link(dst, st):
                raise UnsafePath("symlink")
            if not stat.S_ISREG(st.st_mode):
                raise UnsafePath("not_regular")
        _windows_replace(src, dst)
        return
    os.replace(src_name, dst_name, src_dir_fd=parent, dst_dir_fd=parent)


def read_bytes_stat(path, limit):
    parent, name = os.path.split(os.path.abspath(path))
    open_fn = _windows_open_file if os.name == "nt" else _open_file
    with directory_fd(parent) as pd:
        with os.fdopen(open_fn(pd, name, os.O_RDONLY), "rb") as stream:
            st = os.fstat(stream.fileno())
            if st.st_size > limit:
                raise Oversized("private file exceeds byte limit")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise Oversized("private file exceeds byte limit")
            return data, st


def read_private_text(path, limit):
    raw, _ = read_bytes_stat(path, limit)
    return raw.decode("utf-8")


def is_safe_private_file(path):
    try:
        parent, name = os.path.split(os.path.abspath(path))
        open_fn = _windows_open_file if os.name == "nt" else _open_file
        with directory_fd(parent) as pd:
            os.close(open_fn(pd, name, os.O_RDONLY))
        return True, "ok"
    except FileNotFoundError:
        return False, "missing"
    except UnsafePath as exc:
        return False, exc.reason
    except OSError:
        return False, "unsafe_path"


def _fsync_dir(fd):
    # Some filesystems explicitly do not support directory fsync.
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise


def atomic_write_private(path, text, *, exclusive=False):
    parent, name = os.path.split(os.path.abspath(path))
    if os.name == "nt":
        with directory_fd(parent, create=True) as pd:
            dest = os.path.join(pd, name)
            try:
                target = os.lstat(dest)
            except FileNotFoundError:
                pass
            else:
                if _windows_is_reparse_or_link(dest, target):
                    raise UnsafePath("symlink")
                if not stat.S_ISREG(target.st_mode):
                    raise UnsafePath("not_regular")
                if exclusive:
                    raise FileExistsError(
                        errno.EEXIST, os.strerror(errno.EEXIST), dest
                    )
            temp = os.path.join(pd, ".tmp-" + os.urandom(16).hex())
            fd = os.open(
                temp,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                0o600,
            )
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(text.encode("utf-8"))
                    f.flush()
                    os.fsync(f.fileno())
                if exclusive:
                    os.link(temp, dest)
                else:
                    _windows_replace(temp, dest)
            finally:
                try:
                    _windows_unlink(temp)
                except FileNotFoundError:
                    pass
        return
    with directory_fd(parent, create=True) as pd:
        if not exclusive:
            try:
                target = os.stat(name, dir_fd=pd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                _private(target)
        temp = ".tmp-" + os.urandom(16).hex()
        fd = os.open(
            temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=pd
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(text.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            if exclusive:
                os.link(temp, name, src_dir_fd=pd, dst_dir_fd=pd, follow_symlinks=False)
            else:
                os.replace(temp, name, src_dir_fd=pd, dst_dir_fd=pd)
            _fsync_dir(pd)
        finally:
            try:
                os.unlink(temp, dir_fd=pd)
            except FileNotFoundError:
                pass


@contextlib.contextmanager
def file_lock(lock_path, timeout_sec=1.5, *, shared=False):
    """Existing locks are neither chmod'ed nor recycled. Timed-out calls fail open in the Hook."""
    parent, name = os.path.split(os.path.abspath(lock_path))
    if os.name == "nt":
        with directory_fd(parent, create=True) as pd:
            fd = _windows_open_file(pd, name, os.O_CREAT | os.O_RDWR)
            locked = False
            try:
                deadline = time.monotonic() + max(0.05, float(timeout_sec))
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError as exc:
                        if not _is_win_retryable(exc):
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError("private store lock timed out")
                        time.sleep(0.005)
                yield
            finally:
                if locked:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                os.close(fd)
        return
    with directory_fd(parent, create=True) as pd:
        fd = _open_file(pd, name, os.O_CREAT | os.O_RDWR)
        try:
            deadline = time.monotonic() + max(0.05, float(timeout_sec))
            while True:
                try:
                    fcntl.flock(
                        fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
                    )
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("private store lock timed out")
                    time.sleep(0.005)
            yield
        finally:
            os.close(fd)


_reference_leases = threading.local()


@contextlib.contextmanager
def reference_lock(root, *, exclusive=False):
    """A per-thread shared lease can be nested across publication, binding and journal updates."""
    local = _reference_leases
    if getattr(local, "pid", None) != os.getpid():
        local.pid = os.getpid()
        local.locks = {}
    key = os.path.normcase(_absolute(root))
    held = local.locks.get(key)
    if held:
        if exclusive and held != "exclusive":
            raise RuntimeError("Cannot upgrade a shared reference lease")
        yield
        return
    with file_lock(
        os.path.join(_absolute(root), ".maintenance.lock"),
        shared=not exclusive,
        timeout_sec=3.0,
    ):
        local.locks[key] = "exclusive" if exclusive else "shared"
        try:
            yield
        finally:
            del local.locks[key]


def names_in(path):
    try:
        with directory_fd(path) as pd:
            return sorted(os.listdir(pd))
    except FileNotFoundError:
        return []


def remove_private(path):
    parent, name = os.path.split(os.path.abspath(path))
    if os.name == "nt":
        with directory_fd(parent) as pd:
            full = os.path.join(pd, name)
            st = os.lstat(full)
            if _windows_is_reparse_or_link(full, st):
                raise UnsafePath("symlink")
            if not stat.S_ISREG(st.st_mode):
                raise UnsafePath("not_regular")
            _windows_unlink(full)
        return
    with directory_fd(parent) as pd:
        fd = _open_file(pd, name, os.O_RDONLY)
        try:
            if not os.path.samestat(
                os.fstat(fd), os.stat(name, dir_fd=pd, follow_symlinks=False)
            ):
                raise UnsafePath("file_changed")
            os.unlink(name, dir_fd=pd)
            _fsync_dir(pd)
        finally:
            os.close(fd)


def secure_configured_root(*, apply=False):
    """Explicit v1.3 upgrade for an owned, identifiable anchor directory only."""
    path = os.path.abspath(policy.default_anchor_root())
    if os.name == "nt":
        with directory_fd(path, inspect_root=True):
            pass
        return {"ok": True, "action": "already_private", "mode": "ntfs_user_profile"}
    with directory_fd(path, inspect_root=True) as fd:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            return {"ok": False, "error_code": "UNSAFE_ROOT_OWNER_OR_WRITERS"}
        mode = stat.S_IMODE(st.st_mode)
        if mode == 0o700:
            return {"ok": True, "action": "already_private", "mode": "0700"}
        known_default = _absolute(path) == _absolute(
            os.path.expanduser("~/.antigravity-anchors")
        )
        entries = set(os.listdir(fd))
        infrastructure = {
            ".maintenance.lock",
            ".bindings",
            ".relays",
            ".state",
            ".operations",
            ".snapshots",
            ".locks",
            "policy.json",
            ".DS_Store",
        }
        managed = any(re.fullmatch(r"[A-Za-z0-9._-]+-[a-f0-9]{12}", e) for e in entries)
        expected_only = all(
            e in infrastructure or re.fullmatch(r"[A-Za-z0-9._-]+-[a-f0-9]{12}", e)
            for e in entries
        )
        if not known_default and not (managed and expected_only):
            return {"ok": False, "error_code": "UNRECOGNIZED_ROOT"}
        if apply:
            os.fchmod(fd, 0o700)
            _fsync_dir(fd)
        return {
            "ok": True,
            "action": "secured" if apply else "preview",
            "old_mode": oct(mode),
            "target_mode": "0700",
        }
