"""Identidade e metadados temporais dos arquivos.

`st_ctime` é a mudança de inode, não a criação. O tempo de criação (birth time) só vem do
`statx(2)`, quando o kernel e o sistema de arquivos o informam. Ele não pode ser restaurado:
o Linux não oferece nenhuma interface para gravá-lo.
"""

import ctypes
import ctypes.util
import os
from contextlib import nullcontext
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from vaultgram.local import WINDOWS

AT_FDCWD = -100
AT_SYMLINK_NOFOLLOW = 0x100
STATX_BTIME = 0x800


class _Timestamp(ctypes.Structure):
    _fields_ = (
        ("tv_sec", ctypes.c_int64),
        ("tv_nsec", ctypes.c_uint32),
        ("_reserved", ctypes.c_int32),
    )


class _Statx(ctypes.Structure):
    _fields_ = (
        ("stx_mask", ctypes.c_uint32),
        ("stx_blksize", ctypes.c_uint32),
        ("stx_attributes", ctypes.c_uint64),
        ("stx_nlink", ctypes.c_uint32),
        ("stx_uid", ctypes.c_uint32),
        ("stx_gid", ctypes.c_uint32),
        ("stx_mode", ctypes.c_uint16),
        ("_pad", ctypes.c_uint16),
        ("stx_ino", ctypes.c_uint64),
        ("stx_size", ctypes.c_uint64),
        ("stx_blocks", ctypes.c_uint64),
        ("stx_attributes_mask", ctypes.c_uint64),
        ("stx_atime", _Timestamp),
        ("stx_btime", _Timestamp),
        ("stx_ctime", _Timestamp),
        ("stx_mtime", _Timestamp),
        ("_spare", ctypes.c_uint64 * 16),
    )


@dataclass(frozen=True)
class SourceTimes:
    """Instantes em nanossegundos desde a época Unix (UTC). `None` significa indisponível."""

    created_ns: int | None
    modified_ns: int


@cache
def _statx():
    name = ctypes.util.find_library("c")
    try:
        fn = ctypes.CDLL(name, use_errno=True).statx
    except (OSError, AttributeError):
        return None
    fn.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(_Statx),
    )
    fn.restype = ctypes.c_int
    return fn


def birth_time_ns(path: Path) -> int | None:
    """Tempo de criação do arquivo, ou `None` se o kernel ou o sistema de arquivos não o informam."""
    if WINDOWS:
        return getattr(path.stat(follow_symlinks=False), "st_birthtime_ns", None)
    fn = _statx()
    if fn is None:
        return None
    buf = _Statx()
    try:
        result = fn(
            AT_FDCWD, os.fsencode(path), AT_SYMLINK_NOFOLLOW, STATX_BTIME, ctypes.byref(buf)
        )
    except (ctypes.ArgumentError, ValueError):
        return None
    if result != 0 or not buf.stx_mask & STATX_BTIME:
        return None
    return buf.stx_btime.tv_sec * 1_000_000_000 + buf.stx_btime.tv_nsec


def source_times(path: Path, st: os.stat_result, *, created_ns=None) -> SourceTimes:
    return SourceTimes(created_ns if WINDOWS else birth_time_ns(path), st.st_mtime_ns)


def open_source(path):
    if WINDOWS:
        from vaultgram.winfs import open_source as open_windows_source

        return open_windows_source(path.absolute())
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")


def source_directory(path):
    if WINDOWS:
        from vaultgram.winfs import directory

        return directory(path.absolute())
    return nullcontext()


def source_metadata(fd):
    if WINDOWS:
        from vaultgram.winfs import source_metadata as windows_metadata

        return windows_metadata(fd)
    return None, None, None


def restore_times(fd, created_ns, modified_ns):
    if WINDOWS:
        from vaultgram.winfs import restore_times as restore_windows_times

        return restore_windows_times(fd, created_ns, modified_ns)
    return restore_mtime(fd, modified_ns)


def restore_mtime(fd: int, modified_ns: int | None) -> bool:
    """Restaura só a modificação. Falhas não afetam um arquivo já íntegro."""
    if modified_ns is None:
        return False
    try:
        st = os.fstat(fd)
        os.utime(fd, ns=(st.st_atime_ns, modified_ns))
    except (OSError, OverflowError, ValueError):
        return False
    return True
