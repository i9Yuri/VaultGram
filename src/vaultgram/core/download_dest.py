"""Operações de destino ancoradas em descritores ou handles de diretório."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from vaultgram.local import WINDOWS, windows_absolute, windows_component

from .contracts import VaultError


def _dir_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def changed():
    return VaultError(
        "unsafe_destination",
        "A pasta de destino mudou, contém um link ou não permite publicação segura.",
    )


def absolute(path):
    if WINDOWS:
        try:
            return Path(windows_absolute(path))
        except (ValueError, UnicodeError):
            raise changed() from None
    if ".." in path.parts:
        raise changed()
    return Path(os.path.abspath(path))


def identity(fd):
    if WINDOWS:
        return winfs.identity(fd)
    return os.fstatvfs(fd).f_fsid, os.fstat(fd).st_ino


@contextmanager
def directory(path_or_parts, *, root=None, missing=False, cleanup=False):
    if WINDOWS:
        entered = False
        try:
            with winfs.directory(path_or_parts, root=root, missing=missing, cleanup=cleanup) as fd:
                entered = True
                yield fd
        except OSError as error:
            if entered:
                raise
            if missing and getattr(error, "winerror", None) == 267:
                raise VaultError(
                    "destination_exists", "Já existe um arquivo no lugar da pasta."
                ) from None
            raise changed() from None
        return
    parts = path_or_parts.parts[1:] if root is None else path_or_parts
    fd = os.dup(root) if root is not None else os.open("/", _dir_flags())
    try:
        for part in parts:
            if part in {"..", ".", "/"}:
                raise changed()
            try:
                child = os.open(part, _dir_flags(), dir_fd=fd)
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
    if WINDOWS:
        try:
            return winfs.entry(fd, name)
        except OSError:
            raise changed() from None
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def absent(fd, name):
    if entry(fd, name) is not None:
        raise VaultError("destination_exists", "Já existe um arquivo ou pasta no destino.")


def verify_path(path, fd):
    with directory(path) as current:
        if identity(current) != identity(fd):
            raise changed()


def verify_child(parent, name, fd):
    current = entry(parent, name)
    if WINDOWS:
        matches = current is not None and current.id == identity(fd)
    else:
        matches = current is not None and os.path.samestat(current, os.fstat(fd))
    if not matches:
        raise changed()


def private_directory(fd):
    if WINDOWS:
        return winfs.private_directory(fd)
    info = os.fstat(fd)
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700


def validate_component(name):
    if WINDOWS:
        try:
            windows_component(name)
        except (ValueError, UnicodeError):
            raise VaultError("invalid_name", "O nome de arquivo não é válido no Windows.") from None


def mkdir(parent, name, *, private=False):
    if WINDOWS:
        winfs.mkdir(parent, name, private=private)
    else:
        os.mkdir(name, mode=0o700 if private else 0o777, dir_fd=parent)


def sync(fd):
    if not WINDOWS:
        os.fsync(fd)


def link_count(fd, info):
    if WINDOWS:
        return winfs.link_count(fd)
    return info.st_nlink


def same_file(fd, entry):
    if WINDOWS:
        return winfs.same_file(fd, entry)
    return entry is not None and os.path.samestat(os.fstat(fd), entry)


def same_entries(first, second):
    if WINDOWS:
        return first.id == second.id
    return os.path.samestat(first, second)


def open_file(parent, name, *, write=False):
    if WINDOWS:
        return winfs.open_file(parent, name, write=write, create=write)
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if write:
        flags |= os.O_RDWR | os.O_CREAT
    return os.fdopen(os.open(name, flags, 0o600, dir_fd=parent), "r+b" if write else "rb")


def open_published(parent, name):
    if WINDOWS:
        return winfs.open_file(parent, name, write=True)
    return open_file(parent, name)


def remove_stage(parent, name, stage):
    if WINDOWS:
        winfs.remove_stage(parent, name, stage)
        return
    if entry(stage, "data") is not None:
        os.unlink("data", dir_fd=stage)
    if same_file(stage, entry(parent, name)):
        os.rmdir(name, dir_fd=parent)


def publish(fd, parent, name):
    if WINDOWS:
        winfs.publish(fd, parent, name)
    else:
        os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=parent, follow_symlinks=True)


def reject_queued_windows(db, parent_id, name):
    candidates = db.execute(
        "SELECT path FROM transfer WHERE direction='down' AND dest_identity=? "
        "AND state IN ('queued','running','paused','retry')",
        (parent_id,),
    )
    key = name.upper()
    if any(PureWindowsPath(row[0]).name.upper() == key for row in candidates):
        raise VaultError("destination_busy", "Destino já está na fila.")


if WINDOWS:
    from vaultgram import winfs
