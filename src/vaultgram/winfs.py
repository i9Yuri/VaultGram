"""Handles de arquivos locais e proteção do perfil no Windows.

Importado apenas no Windows. Nomes relativos são sempre um único componente validado.
"""

import ctypes as c
import msvcrt
import os
import stat
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .local import windows_absolute, windows_component

kernel = c.WinDLL("kernel32", use_last_error=True)
nt = c.WinDLL("ntdll")
advapi = c.WinDLL("advapi32", use_last_error=True)
crypt = c.WinDLL("crypt32", use_last_error=True)

P = c.c_void_p
U = w.ULONG
H = w.HANDLE
D = w.DWORD
HANDLE_ERROR = P(-1).value
READ = 0x80000000
WRITE = 0x40000000
DELETE = 0x10000
READ_CONTROL = 0x20000
SYNC = 0x100000
ATTRIBUTES = 0x80
TRAVERSE = 0x20
SHARE_READ = 1
SHARE_WRITE = 2
SHARE_ALL = 7
DIRECTORY = 1
NON_DIRECTORY = 0x40
WRITE_THROUGH = 2
OPEN = 1
CREATE = 2
OPEN_IF = 3
REPARSE = 0x400
DIR_ATTRIBUTE = 0x10
UNIX_EPOCH = 116444736000000000


class UnicodeString(c.Structure):
    _fields_ = (("length", w.USHORT), ("capacity", w.USHORT), ("buffer", P))


class ObjectAttributes(c.Structure):
    _fields_ = (
        ("length", U),
        ("root", H),
        ("name", c.POINTER(UnicodeString)),
        ("flags", U),
        ("security", P),
        ("qos", P),
    )


class IoStatus(c.Structure):
    _fields_ = (("status_or_pointer", P), ("information", c.c_size_t))


class FileId(c.Structure):
    _fields_ = (("volume", c.c_uint64), ("id", c.c_ubyte * 16))


class VolumeFileTime(c.Structure):
    _fields_ = (
        ("created", c.c_int64),
        ("accessed", c.c_int64),
        ("modified", c.c_int64),
        ("changed", c.c_int64),
        ("attributes", D),
    )


class FileStandard(c.Structure):
    _fields_ = (
        ("allocation", c.c_int64),
        ("size", c.c_int64),
        ("links", D),
        ("delete_pending", w.BOOLEAN),
        ("directory", w.BOOLEAN),
    )


class LinkInfo(c.Structure):
    _fields_ = (("replace", w.BOOLEAN), ("root", H), ("length", U), ("name", w.WCHAR * 1))


class Blob(c.Structure):
    _fields_ = (("size", D), ("data", P))


class Acl(c.Structure):
    _fields_ = (
        ("revision", c.c_byte),
        ("reserved", c.c_byte),
        ("size", w.USHORT),
        ("count", w.USHORT),
        ("padding", w.USHORT),
    )


def _bind(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


_close = _bind(kernel, "CloseHandle", w.BOOL, H)
_free = _bind(kernel, "LocalFree", H, H)
_create_file = _bind(kernel, "CreateFileW", H, w.LPCWSTR, D, D, P, D, D, H)
_move = _bind(kernel, "MoveFileExW", w.BOOL, w.LPCWSTR, w.LPCWSTR, D)
_drive_type = _bind(kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)
_volume = _bind(kernel, "GetVolumeInformationByHandleW", w.BOOL, H, P, D, P, P, P, P, D)
_mount_name = _bind(kernel, "GetFinalPathNameByHandleW", D, H, P, D, D)
_query = _bind(kernel, "GetFileInformationByHandleEx", w.BOOL, H, w.INT, P, D)
_set_info = _bind(kernel, "SetFileInformationByHandle", w.BOOL, H, w.INT, P, D)
_set_time = _bind(kernel, "SetFileTime", w.BOOL, H, P, P, P)
_nt_create = _bind(nt, "NtCreateFile", w.LONG, P, D, P, P, P, U, U, U, U, P, U)
_nt_set = _bind(nt, "NtSetInformationFile", w.LONG, H, P, P, U, w.INT)
_status_error = _bind(nt, "RtlNtStatusToDosError", U, w.LONG)
_current_process = _bind(kernel, "GetCurrentProcess", H)
_open_token = _bind(advapi, "OpenProcessToken", w.BOOL, H, D, P)
_token_info = _bind(advapi, "GetTokenInformation", w.BOOL, H, w.INT, P, D, P)
_sid_string = _bind(advapi, "ConvertSidToStringSidW", w.BOOL, P, P)
_make_sd = _bind(
    advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL, w.LPCWSTR, D, P, P
)
_security = _bind(advapi, "GetSecurityInfo", D, H, w.INT, D, P, P, P, P, P)
_get_dacl = _bind(advapi, "GetSecurityDescriptorDacl", w.BOOL, P, P, P, P)
_get_owner = _bind(advapi, "GetSecurityDescriptorOwner", w.BOOL, P, P, P)
_control = _bind(advapi, "GetSecurityDescriptorControl", w.BOOL, P, P, P)
_equal_sid = _bind(advapi, "EqualSid", w.BOOL, P, P)
_protect = _bind(crypt, "CryptProtectData", w.BOOL, P, w.LPCWSTR, P, P, P, D, P)
_unprotect = _bind(crypt, "CryptUnprotectData", w.BOOL, P, P, P, P, P, D, P)


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def _nt_check(status):
    if status < 0:
        raise c.WinError(_status_error(status))


def _info(handle, number, value):
    _check(_query(handle, number, c.byref(value), c.sizeof(value)))
    return value


def _file_times(handle):
    return _info(handle, 0, VolumeFileTime())


def _reject_reparse(handle):
    if _file_times(handle).attributes & REPARSE:
        raise PermissionError("Pontos de nova análise são incompatíveis com esta operação.")


@contextmanager
def _volume_root(anchor):
    if _drive_type(anchor) != 3:  # DRIVE_FIXED
        raise PermissionError("É necessário um volume NTFS local fixo.")
    handle = _create_file(
        "\\\\?\\" + anchor, ATTRIBUTES | TRAVERSE | SYNC, SHARE_READ, None, 3, 0x02200000, None
    )
    if handle == HANDLE_ERROR:
        _check(False)
    try:
        fs = c.create_unicode_buffer(32)
        name = c.create_unicode_buffer(128)
        _check(_volume(handle, None, 0, None, None, None, fs, len(fs)))
        length = _mount_name(handle, name, len(name), 1)  # VOLUME_NAME_GUID
        if (
            fs.value != "NTFS"
            or not 0 < length < len(name)
            or not name.value.startswith("\\\\?\\Volume{")
            or not name.value.endswith("}\\")
        ):
            raise PermissionError("É necessária a raiz de um volume NTFS local.")
        _reject_reparse(handle)
        yield handle
    finally:
        _close(handle)


def _open(parent, name, *, rights=ATTRIBUTES, share=SHARE_READ, how=OPEN, options=0, security=None):
    windows_component(name)
    raw = name.encode("utf-16-le")
    buffer = c.create_string_buffer(raw)
    string = UnicodeString(len(raw), len(raw), c.addressof(buffer))
    # OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE.
    flags = options | 0x20  # FILE_SYNCHRONOUS_IO_NONALERT
    if not options & DIRECTORY:
        flags |= 0x200000  # FILE_OPEN_REPARSE_POINT (não combinar com FILE_DIRECTORY_FILE).
    attrs = ObjectAttributes(
        c.sizeof(ObjectAttributes), parent, c.pointer(string), 0x1040, security, None
    )
    handle = H()
    _nt_check(
        _nt_create(
            c.byref(handle),
            rights | SYNC,
            c.byref(attrs),
            c.byref(IoStatus()),
            None,
            0,
            share,
            how,
            flags,
            None,
            0,
        )
    )
    try:
        _reject_reparse(handle)
    except BaseException:
        _close(handle)
        raise
    return handle.value


@contextmanager
def child(parent, name, **kwargs):
    handle = _open(parent, name, **kwargs)
    try:
        yield handle
    finally:
        _close(handle)


@contextmanager
def directory(path_or_parts, *, root=None, missing=False, cleanup=False):
    with ExitStack() as stack:
        if root is None:
            path = windows_absolute(path_or_parts)
            root = stack.enter_context(_volume_root(path.anchor))
            parts = path.parts[1:]
        else:
            parts = path_or_parts
        for index, name in enumerate(parts):
            rights = ATTRIBUTES | READ_CONTROL | TRAVERSE
            if cleanup and index == len(parts) - 1:
                rights |= DELETE
            try:
                # O NTFS reabre o diretório com escrita ao publicar um hard link.
                # Sem FILE_SHARE_DELETE, a renomeação continua bloqueada.
                root = stack.enter_context(
                    child(root, name, rights=rights, share=SHARE_READ | SHARE_WRITE)
                )
                if not _file_times(root).attributes & DIR_ATTRIBUTE:
                    raise c.WinError(267)  # ERROR_DIRECTORY
            except FileNotFoundError:
                if not missing:
                    raise
                yield None
                return
        yield root


def identity(handle):
    info = _info(handle, 18, FileId())
    file_id = bytes(info.id)
    if not any(file_id):
        raise PermissionError("O sistema de arquivos não informou a identidade.")
    return "ntfs", info.volume, file_id.hex()


def _ns(ticks):
    return (ticks - UNIX_EPOCH) * 100 if ticks else None


def source_metadata(fd):
    times = _file_times(msvcrt.get_osfhandle(fd))
    return identity(msvcrt.get_osfhandle(fd)), _ns(times.created), _ns(times.changed)


@dataclass(frozen=True)
class Entry:
    id: tuple
    st_mode: int


def entry(parent, name):
    try:
        with child(parent, name, share=SHARE_ALL) as handle:
            info = _info(handle, 1, FileStandard())
            mode = stat.S_IFDIR if info.directory else stat.S_IFREG
            return Entry(identity(handle), mode)
    except FileNotFoundError:
        return None


@cache
def _sid(token_info_class=1):
    token, count = H(), D()
    _check(_open_token(_current_process(), 8, c.byref(token)))
    try:
        _token_info(token, token_info_class, None, 0, c.byref(count))
        data = c.create_string_buffer(count.value)
        _check(_token_info(token, token_info_class, data, count, c.byref(count)))
        sid = P.from_buffer(data)
        string = w.LPWSTR()
        _check(_sid_string(sid, c.byref(string)))
        try:
            return string.value
        finally:
            _free(c.cast(string, H))
    finally:
        _close(token)


@contextmanager
def private_descriptor(*, owner=None):
    sid = _sid()
    descriptor = P()
    sddl = f"O:{owner or sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)"
    _check(_make_sd(sddl, 1, c.byref(descriptor), None))
    try:
        yield descriptor
    finally:
        _free(descriptor)


def _dacl(descriptor, *, inherited_flags=None):
    present, defaulted, acl = w.BOOL(), w.BOOL(), c.POINTER(Acl)()
    _check(_get_dacl(descriptor, c.byref(present), c.byref(acl), c.byref(defaulted)))
    if not present or not acl:
        return None
    start = c.addressof(acl.contents) + c.sizeof(Acl)
    entries = []
    for _ in range(acl.contents.count):
        size = w.USHORT.from_address(start + 2).value
        ace = c.string_at(start, size)
        if inherited_flags is not None:
            if ace[1] != inherited_flags:
                return None
            ace = ace[:1] + b"\x03" + ace[2:]  # Compare with the root's inheritable ACE.
        entries.append(ace)
        start += size
    return sorted(entries)


def _private_acl(handle, *, inherited_flags=None):
    # READ_CONTROL não participa dos modos de compartilhamento de leitura/escrita.
    actual = P()
    error = _security(handle, 1, 5, None, None, None, None, c.byref(actual))
    if error:
        raise c.WinError(error)
    try:
        control, rev = w.USHORT(), D()
        _check(_control(actual, c.byref(control), c.byref(rev)))
        with private_descriptor() as expected:
            a, b, defaulted = P(), P(), w.BOOL()
            _check(_get_owner(actual, c.byref(a), c.byref(defaulted)))
            _check(_get_owner(expected, c.byref(b), c.byref(defaulted)))
            if (
                not (inherited_flags is not None or control.value & 0x1000)
                or not a
                or not b
                or _dacl(actual, inherited_flags=inherited_flags) != _dacl(expected)
            ):
                return False
            if _equal_sid(a, b):
                return True
        if inherited_flags is None:
            return False
        # Objetos herdados podem receber o TokenOwner do processo elevado.
        # A DACL exata já foi conferida; raízes explícitas só aceitam o usuário.
        with private_descriptor(owner=_sid(4)) as inherited:  # TokenOwner
            _check(_get_owner(inherited, c.byref(b), c.byref(defaulted)))
            return bool(b and _equal_sid(a, b))
    finally:
        _free(actual)


def private_directory(handle):
    return _private_acl(handle)


def read_secret(path):
    with directory(path.parent) as parent, open_file(parent, path.name) as stream:
        handle = msvcrt.get_osfhandle(stream.fileno())
        if not _private_acl(handle, inherited_flags=0x10) and not _private_acl(handle):
            raise PermissionError("O arquivo do perfil requer uma DACL privada.")
        return stream.read()


def verify_profile_tree(path):
    # SeChangeNotifyPrivilege permite atravessar o pai. Valide também as ACLs dos filhos.
    def raise_error(error):
        raise error

    with directory(path) as root:
        if not private_directory(root):
            raise PermissionError("O diretório do perfil precisa de uma DACL privada.")
        for folder, dirs, files in path.walk(on_error=raise_error):
            parts = folder.relative_to(path).parts
            with directory(parts, root=root) as parent:
                for name in (*dirs, *files):
                    with child(
                        parent, name, rights=ATTRIBUTES | READ_CONTROL, share=SHARE_ALL
                    ) as handle:
                        is_dir = bool(_file_times(handle).attributes & DIR_ATTRIBUTE)
                        flags = 0x13 if is_dir else 0x10
                        if not _private_acl(handle, inherited_flags=flags) and not _private_acl(
                            handle
                        ):
                            raise PermissionError("O perfil contém um item com DACL inadequada.")


def mkdir(parent, name, *, private=False):
    with ExitStack() as stack:
        security = stack.enter_context(private_descriptor()) if private else None
        stack.enter_context(
            child(parent, name, how=CREATE, options=DIRECTORY | WRITE_THROUGH, security=security)
        )


def ensure_private(path):
    path = Path(windows_absolute(path))
    if not path.name:
        raise PermissionError("A raiz do volume não pode ser usada como perfil.")
    if not path.parent.exists():
        ensure_private(path.parent)
    with directory(path.parent) as parent:
        try:
            mkdir(parent, path.name, private=True)
        except FileExistsError:
            pass
        with directory((path.name,), root=parent) as handle:
            if not private_directory(handle):
                raise PermissionError("O diretório requer uma DACL privada do VaultGram.")


def _fd(handle, flags):
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _close(handle)
        raise


def open_file(parent, name, *, write=False, create=False):
    rights = READ | (WRITE if write else 0)
    handle = _open(
        parent,
        name,
        rights=rights,
        how=OPEN_IF if create else OPEN,
        options=NON_DIRECTORY | (WRITE_THROUGH if write else 0),
    )
    return os.fdopen(_fd(handle, os.O_RDWR if write else os.O_RDONLY), "r+b" if write else "rb")


@contextmanager
def open_source(path):
    with directory(path.parent) as parent, open_file(parent, path.name) as stream:
        yield stream


def catalog_fd(path):
    with directory(path.parent) as parent:
        handle = _open(
            parent, path.name, rights=READ | WRITE, share=3, how=OPEN_IF, options=NON_DIRECTORY
        )
        return _fd(handle, os.O_RDWR)


def link_count(fd):
    return _info(msvcrt.get_osfhandle(fd), 1, FileStandard()).links


def same_file(fd, info):
    return info is not None and info.id == identity(msvcrt.get_osfhandle(fd))


def publish(fd, parent, name):
    windows_component(name)
    raw = name.encode("utf-16-le")
    size = c.sizeof(LinkInfo) + len(raw)
    buffer = c.create_string_buffer(size)
    info = LinkInfo.from_buffer(buffer)
    info.root = parent
    info.length = len(raw)
    c.memmove(c.addressof(buffer) + LinkInfo.name.offset, raw, len(raw))
    _nt_check(_nt_set(msvcrt.get_osfhandle(fd), c.byref(IoStatus()), buffer, size, 11))


def _delete(handle):
    delete = w.BOOLEAN(1)
    _check(_set_info(handle, 4, c.byref(delete), c.sizeof(delete)))


def remove_stage(parent, name, stage):
    try:
        with child(stage, "data", rights=DELETE | ATTRIBUTES, options=NON_DIRECTORY) as handle:
            _delete(handle)
    except FileNotFoundError:
        pass
    _delete(stage)


def restore_times(fd, created_ns, modified_ns):
    def filetime(ns):
        ticks = None if ns is None else ns // 100 + UNIX_EPOCH
        return c.c_uint64(ticks) if ticks is not None and 0 < ticks < 2**63 else None

    created, modified = filetime(created_ns), filetime(modified_ns)
    return bool(
        (created is not None or modified is not None)
        and _set_time(
            msvcrt.get_osfhandle(fd),
            c.byref(created) if created is not None else None,
            None,
            c.byref(modified) if modified is not None else None,
        )
    )


def replace_file(source, target):
    # MOVEFILE_WRITE_THROUGH | MOVEFILE_REPLACE_EXISTING, no cross-volume copy.
    _check(_move(str(source), str(target), 0x9))


def dpapi(data, *, encrypt):
    # CRYPTPROTECT_UI_FORBIDDEN, user scope. Copie o resultado antes de liberar o buffer nativo.
    buf = c.create_string_buffer(data)
    source, result = Blob(len(data), c.addressof(buf)), Blob()
    operation = _protect if encrypt else _unprotect
    try:
        _check(operation(c.byref(source), None, None, None, None, 1, c.byref(result)))
        return c.string_at(result.data, result.size)
    finally:
        c.memset(buf, 0, len(data))
        if result.data:
            c.memset(result.data, 0, result.size)
            _free(result.data)
