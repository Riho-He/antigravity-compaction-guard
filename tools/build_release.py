"""Build the distributable archive from this standalone plugin checkout."""
import argparse
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "compaction-guard"
FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def source_files(root):
    """Ignore VCS metadata and reject build debris in the release input."""
    files = []
    for parent, folders, names in os.walk(root):
        folders[:] = sorted(name for name in folders if name != ".git")
        # Linked worktrees and submodules store the Git database path in a plain file.
        names = [name for name in names if name != ".git"]
        for name in folders + names:
            path = Path(parent, name)
            if path.is_symlink():
                raise ValueError("Symbolic link in release input: " + str(path.relative_to(root)))
            if name in {"__pycache__", ".DS_Store", ".pytest_cache", ".coverage", ".env", ".venv"}:
                raise ValueError("Unexpected local file in release input: " + name)
        for name in names:
            path = Path(parent, name)
            if not stat.S_ISREG(path.stat().st_mode) or path.suffix in {".pyc", ".pyo", ".zip"}:
                raise ValueError("Unexpected release input: " + str(path.relative_to(root)))
            files.append(path.relative_to(root))
    return sorted(files)


def write_archive(root, output):
    root, output = root.resolve(), output.resolve()
    if output == root or root in output.parents:
        raise ValueError("Choose a destination outside the source tree.")
    files = source_files(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".release-", delete=False) as stream:
        staged = Path(stream.name)
    try:
        # Stored entries make bytes independent of platform zlib versions.
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_STORED) as archive:
            for relative in files:
                entry = zipfile.ZipInfo(PACKAGE + "/" + relative.as_posix(), FIXED_TIMESTAMP)
                entry.create_system = 3
                entry.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(entry, (root / relative).read_bytes())
        with zipfile.ZipFile(staged) as archive:
            expected = [PACKAGE + "/" + file.as_posix() for file in files]
            if archive.namelist() != expected or archive.testzip() is not None:
                raise ValueError("Archive inventory or CRC differs from source.")
            for name, path in zip(expected, files):
                if archive.read(name) != (root / path).read_bytes():
                    raise ValueError("Source changed during packaging: " + path.as_posix())
        staged.chmod(0o644)
        os.replace(staged, output)
    finally:
        if staged.exists():
            staged.unlink()
    return len(files), hashlib.sha256(output.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="ZIP destination outside the source tree")
    args = parser.parse_args()
    count, digest = write_archive(ROOT, args.output)
    print(f"{digest}  {args.output.name} ({count} files)")


if __name__ == "__main__":
    main()

