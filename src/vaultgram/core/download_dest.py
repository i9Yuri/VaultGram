"""Operações de destino ancoradas em descritores de diretório no Linux."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .contracts import VaultError

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def changed():
    return VaultError("unsafe_destination", "A pasta de destino mudou ou contém um link simbólico.")


def absolute(path):
    if ".." in path.parts:
        raise changed()
    return Path(os.path.abspath(path))


def identity(fd):
    return os.fstatvfs(fd).f_fsid, os.fstat(fd).st_ino


@contextmanager
def directory(parts, *, root=None, missing=False):
    fd = os.dup(root) if root is not None else os.open("/", DIR_FLAGS)
    try:
        for part in parts:
            if part in {"..", ".", "/"}:
                raise changed()
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if missing:
                    yield None
                    return
                raise changed() from None
            except (NotADirectoryError, PermissionError):
                if missing:
                    info = entry(fd, part)
                    if info is not None and not (
                        stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode)
                    ):
                        raise VaultError(
                            "destination_exists", "Já existe um arquivo no lugar da pasta."
                        ) from None
                raise changed() from None
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def entry(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def absent(fd, name):
    if entry(fd, name) is not None:
        raise VaultError("destination_exists", "Já existe um arquivo ou pasta no destino.")


def verify_path(path, fd):
    with directory(path.parts[1:]) as current:
        if identity(current) != identity(fd):
            raise changed()


def verify_child(parent, name, fd):
    current = entry(parent, name)
    if current is None or not os.path.samestat(current, os.fstat(fd)):
        raise changed()


def private_directory(fd):
    info = os.fstat(fd)
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
