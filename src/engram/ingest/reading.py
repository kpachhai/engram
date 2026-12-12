"""Read a document engram has opened, refusing anything but a regular file under a cap."""

from __future__ import annotations

import os
import stat

from engram.errors import IngestError


def read_regular(fd: int, label: str, *, max_bytes: int) -> bytes:
    """Read the file open at ``fd`` and close it; ``label`` names it in an error.

    The file is checked before it is read, so a directory or a pipe is refused rather than
    read or waited on, and the read stops one byte past ``max_bytes``.

    Raises:
        IngestError: when ``fd`` is not a regular file, or is or grows over ``max_bytes``.
    """
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            msg = f"{label}: not a regular file"
            raise IngestError(msg)
        if info.st_size > max_bytes:
            msg = f"{label}: {info.st_size} bytes is over the {max_bytes}-byte cap"
            raise IngestError(msg)
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        msg = f"{label}: could not be read ({exc.strerror or exc})"
        raise IngestError(msg) from exc
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        msg = f"{label}: grew past the {max_bytes}-byte cap while it was read"
        raise IngestError(msg)
    return data


__all__ = ["read_regular"]
