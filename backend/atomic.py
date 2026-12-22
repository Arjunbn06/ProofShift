import os
import secrets
from pathlib import Path


def contained(root: Path, relative: str) -> Path:
    """Reject aliases, including symlinks to other files inside the tree."""
    path = root.absolute()
    if path.is_symlink():
        raise ValueError("Linked root")
    for part in relative.split("/"):
        if part in ("", ".", "..") or "\\" in part:
            raise ValueError("Invalid path component")
        path /= part
        if path.is_symlink():
            raise ValueError("Linked path component")
    return path


def publish(path: Path, text: str, *, root: Path):
    relative = path.absolute().relative_to(root.absolute())
    target = contained(root, relative.as_posix())
    # Pin each directory while descending, including during replacement.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        tmp = ".publish-" + secrets.token_hex(16)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, target.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(tmp, dir_fd=directory)
            raise
    finally:
        os.close(directory)
