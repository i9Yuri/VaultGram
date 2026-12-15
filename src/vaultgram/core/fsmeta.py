"""Metadados temporais do sistema de arquivos no Linux.

`st_ctime` é a mudança de inode, não a criação. O tempo de criação (birth time) só vem do
`statx(2)`, quando o kernel e o sistema de arquivos o informam. Ele não pode ser restaurado:
o Linux não oferece nenhuma interface para gravá-lo.
"""

import ctypes
import ctypes.util
import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path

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


def source_times(path: Path, st: os.stat_result) -> SourceTimes:
    return SourceTimes(birth_time_ns(path), st.st_mtime_ns)


def restore_mtime(path: Path, modified_ns: int | None) -> bool:
    """Restaura só a modificação. Falhas não afetam um arquivo já íntegro."""
    if modified_ns is None:
        return False
    try:
        st = os.stat(path, follow_symlinks=False)
        os.utime(path, ns=(st.st_atime_ns, modified_ns), follow_symlinks=False)
    except (OSError, OverflowError, ValueError):
        return False
    return True
