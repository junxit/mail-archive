"""Replacing small files safely, for the config file and the log salt.

The vault has its own, stricter writer, which never replaces a file (D2).
"""

import os
import secrets
from pathlib import Path


def write_atomically(path: Path, data: bytes, *, mode: int) -> None:
    """Replace a file's contents in one step, so a crash leaves either the old file or the new one.

    The data goes to a temporary file in the same directory, is flushed to disk, and is then
    renamed over the file. If ``path`` is a symlink, the file it points to is replaced and the
    link is kept.

    Args:
        path: The file to write. Its directory must exist.
        data: The new contents.
        mode: Permission bits for the new file, such as ``0o600``.

    Raises:
        OSError: If the file can't be written. The original file is left as it was.
    """
    target = path.resolve()
    temp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "wb") as file:
            os.fchmod(file.fileno(), mode)  # os.open's mode is narrowed by the umask.
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
