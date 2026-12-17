"""Caminhos e operações locais usados pelo núcleo, sessão e desktop."""

import errno
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

WINDOWS = os.name == "nt"


def windows_component(name):
    if (
        not name
        or name[-1] in " ."
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
        or len(name.encode("utf-16-le")) > 510
        or re.fullmatch(
            r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]",
            name.split(".", 1)[0].rstrip(" ").upper(),
        )
    ):
        raise ValueError("Componente de caminho inválido no Windows.")


def windows_absolute(path):
    path = PureWindowsPath(path)
    if not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
        raise ValueError("É necessário um caminho absoluto em uma unidade local.")
    for name in path.parts[1:]:
        windows_component(name)
    return path


def app_directories(*, windows=WINDOWS):
    home = Path.home()
    if windows:
        base = PureWindowsPath(os.environ.get("LOCALAPPDATA") or str(home / "AppData/Local"))
        if WINDOWS:
            base = Path(base)
        root = base / "VaultGram"
        return root / "config", root / "data", root / "cache"
    # Estes caminhos são o contrato histórico da sessão e do perfil de teste.
    return home / ".config/vaultgram", home / ".local/share/vaultgram", home / ".cache/vaultgram"


def is_link(path):
    if WINDOWS:
        try:
            return bool(path.lstat().st_file_attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
        except FileNotFoundError:
            return False
    return path.is_symlink()


def private_dir(path):
    if WINDOWS:
        from .winfs import ensure_private

        ensure_private(path)
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


def session_directories(config, data):
    if WINDOWS:
        for path in (config, data, data / "tdlib_db", data / "tdlib_files"):
            private_dir(path)
        from .winfs import verify_profile_tree

        for root in (data / "tdlib_db", data / "tdlib_files"):
            verify_profile_tree(root)


def protect_secret(data):
    if WINDOWS:
        from .winfs import dpapi

        return dpapi(data, encrypt=True)
    return data


def unprotect_secret(data):
    if WINDOWS:
        from .winfs import dpapi

        return dpapi(data, encrypt=False)
    return data


def sync_directory(path):
    if not WINDOWS:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish_bytes(path, data, *, replace=False):
    """Prepara, grava e fecha o temporário no próprio volume antes de publicar."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if not replace:
            os.link(temporary, path)
        elif WINDOWS:
            from .winfs import replace_file

            replace_file(temporary, path)
        else:
            os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def temporary_work(*, prefix):
    root = None
    if WINDOWS:
        root = app_directories()[2]
        private_dir(root)
    with tempfile.TemporaryDirectory(prefix=prefix, dir=root) as work:
        yield work


def catalog_file(path):
    if WINDOWS:
        from .winfs import catalog_fd

        return catalog_fd(path)
    return os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)


def lock_catalog(fd):
    if WINDOWS:
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno == errno.EACCES:
                raise BlockingIOError from None
            raise
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
