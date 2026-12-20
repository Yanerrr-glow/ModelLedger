"""Keep staging directories occupied until their last participating process exits."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt
    import subprocess

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _duplicate_handle = _kernel32.DuplicateHandle
    _duplicate_handle.argtypes = (
        wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    )
    _duplicate_handle.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
else:
    import fcntl


_MARKER = ".modelledger-lease"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_PREFIX = re.compile(r"[A-Za-z0-9.][A-Za-z0-9._-]*-")
_UUID = re.compile(r"[0-9a-f]{32}")
_active_leases = {}


def _path_and_prefix(parent: Path, prefix: str) -> Path:
    if not _PREFIX.fullmatch(prefix):
        raise ValueError(f"Invalid staging prefix: {prefix!r}")
    return Path(os.path.abspath(parent))


def _plain(info: os.stat_result) -> bool:
    return bool(info.st_ino) and not getattr(info, "st_file_attributes", 0) & _REPARSE_POINT


def _directory(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and _plain(info)


def _regular_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _plain(info)


def _parent_identity(parent: Path) -> os.stat_result:
    info = parent.lstat()
    if not _directory(info) or parent.resolve(strict=True) != parent:
        raise OSError(f"Unsafe staging parent: {parent}")
    return info


def _open_lease(marker: Path, *, create: bool = False):
    if os.name == "nt":
        # File sharing is tied to the open file object and survives inheritance.
        generic_read_write = 0xC0000000
        create_new, open_existing = 1, 3
        open_reparse_point = 0x00200000
        handle = _create_file(
            str(marker), generic_read_write, 0, None,
            create_new if create else open_existing, open_reparse_point, None,
        )
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            _close_handle(handle)
            raise
    else:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(marker, flags, 0o600)

    try:
        if os.name != "nt":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _ownership_record(folder: Path, info: os.stat_result) -> bytes:
    return f"ModelLedger staging lease 1\n{folder.name}\n{info.st_dev}:{info.st_ino}\n".encode("ascii")


def _remove_payload(folder: Path, marker: Path, folder_info: os.stat_result) -> None:
    # Validate the entire tree before deleting anything. Refuse links, reparse
    # points and special files, including hard links to files outside staging.
    pending = [folder]
    directories = {folder: folder_info}
    entries = []
    while pending:
        directory = pending.pop()
        if not os.path.samestat(_parent_identity(directory), directories[directory]):
            raise OSError(f"Staging directory changed during cleanup: {directory}")
        for path in directory.iterdir():
            if path == marker:
                continue
            info = path.lstat()
            is_directory = _directory(info)
            if is_directory:
                directories[path] = info
                pending.append(path)
            elif not _regular_file(info):
                raise OSError(f"Unsafe staging entry: {path}")
            entries.append((path, info, is_directory))

    for path, original, is_directory in reversed(entries):
        info = path.lstat()
        valid = _directory(info) if is_directory else _regular_file(info)
        if not (valid and os.path.samestat(original, info)
                and os.path.samestat(_parent_identity(path.parent), directories[path.parent])):
            raise OSError(f"Staging entry changed during cleanup: {path}")
        if is_directory:
            path.rmdir()
        else:
            if os.name == "nt" and not info.st_mode & stat.S_IWRITE:
                path.chmod(stat.S_IREAD | stat.S_IWRITE)
            path.unlink()


def _cleanup_folder(folder: Path, parent_info: os.stat_result) -> None:
    try:
        info = folder.lstat()
        if not _directory(info):
            return
        marker = folder / _MARKER
        marker_info = marker.lstat()
        record = _ownership_record(folder, info)
        if not _regular_file(marker_info) or marker_info.st_size != len(record):
            return
        with _open_lease(marker) as stream:
            opened = os.fstat(stream.fileno())
            if not _regular_file(opened) or not os.path.samestat(opened, marker_info):
                return
            if stream.read(len(record) + 1) != record:
                return
            current = folder.lstat()
            if not (_directory(current) and os.path.samestat(current, info)
                    and os.path.samestat(_parent_identity(folder.parent), parent_info)):
                return
            _remove_payload(folder, marker, info)

        # Windows requires the marker handle to close before unlinking. A
        # racing cleaner can only see an empty staging directory at this point.
        current = folder.lstat()
        current_marker = marker.lstat()
        if (_directory(current) and os.path.samestat(current, info)
                and _regular_file(current_marker) and os.path.samestat(current_marker, marker_info)
                and os.path.samestat(_parent_identity(folder.parent), parent_info)):
            marker.unlink()
            folder.rmdir()
    except OSError:
        # An unavailable, occupied or changed directory is not safe to reclaim.
        pass


def cleanup_abandoned(parent: Path, prefix: str) -> None:
    """Reclaim only staging directories with valid ownership and an available lease."""
    parent = _path_and_prefix(parent, prefix)
    try:
        parent_info = _parent_identity(parent)
        for folder in parent.iterdir():
            if folder.name.startswith(prefix) and _UUID.fullmatch(folder.name[len(prefix):]):
                _cleanup_folder(folder, parent_info)
    except OSError:
        pass


@contextmanager
def leased_directory(parent: Path, prefix: str):
    """Create an occupied staging directory and release it on exit."""
    parent = _path_and_prefix(parent, prefix)
    parent_info = _parent_identity(parent)
    folder = parent / f"{prefix}{uuid4().hex}"
    folder.mkdir()
    try:
        with _open_lease(folder / _MARKER, create=True) as stream:
            stream.write(_ownership_record(folder, folder.lstat()))
            os.fsync(stream.fileno())
            _active_leases[folder] = stream
            try:
                yield folder
            finally:
                del _active_leases[folder]
    finally:
        _cleanup_folder(folder, parent_info)


@contextmanager
def lease_subprocess_kwargs(folder: Path, *additional: Path):
    """Keep the directory occupied in a child process after this process exits."""
    streams = {_active_leases[folder]}
    streams.update(_active_leases[path] for path in additional if path in _active_leases)
    fds = tuple(stream.fileno() for stream in streams)
    if os.name == "nt":
        process = _kernel32.GetCurrentProcess()
        handles = []
        duplicate_same_access = 2
        try:
            for fd in fds:
                child_handle = wintypes.HANDLE()
                if not _duplicate_handle(process, msvcrt.get_osfhandle(fd), process,
                                         ctypes.byref(child_handle), 0, True, duplicate_same_access):
                    raise ctypes.WinError(ctypes.get_last_error())
                handles.append(child_handle.value)
            # Restrict inheritance to these handles and keep the inheritable
            # duplicates open only for the duration of subprocess.Popen.
            startupinfo = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
            yield {"startupinfo": startupinfo, "close_fds": True}
        finally:
            for handle in handles:
                _close_handle(handle)
    else:
        yield {"pass_fds": fds}
