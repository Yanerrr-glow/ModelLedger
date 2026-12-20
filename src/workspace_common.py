"""Filesystem primitives and shared definitions for workspace storage."""

from codecs import getincrementaldecoder
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4
from weakref import WeakValueDictionary

if __package__:
    from . import gh_archive
else:
    import gh_archive

if os.name == "nt":
    import msvcrt
else:
    import fcntl


INTERNAL = ".modelledger"
ZONES = {"models": "模型", "scripts": "脚本", "images": "图片", "texts": "文本"}
LEGACY_ZONES = {key: value for key, value in ZONES.items() if key != "scripts"}
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp", ".svg": "image/svg+xml"}
TEXTS = {".md", ".txt", ".json", ".csv", ".yaml", ".yml", ".ini", ".log"}
IGNORED = {INTERNAL, ".git", "__pycache__", ".ds_store", "thumbs.db", "desktop.ini"}
IGNORED_SUFFIXES = (".3dmbak", ".3dm.bak", ".3dm.rhl", ".tmp", ".gh~", ".ghx~", ".gh.autosave")
MAX_TEXT = 512 * 1024
MODEL_ID = re.compile(r"m_[0-9a-f]{32}\Z")
SCRIPT_ID = re.compile(r"s_[0-9a-f]{32}\Z")
RESTORE_ID = re.compile(r"rst_[0-9a-f]{32}\Z")
NAME_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_LOCKS = WeakValueDictionary()
_LOCKS_GUARD = Lock()


class WorkspaceError(ValueError):
    def __init__(self, status, message, code=None, **details):
        super().__init__(message)
        self.status = status
        self.code = code or {404: "NOT_FOUND", 409: "CONFLICT", 503: "RHINO_OFFLINE"}.get(status, "INVALID")
        self.details = details


def ignored(name):
    name = name.casefold()
    return name in IGNORED or name.startswith("~$") or name.endswith(IGNORED_SUFFIXES)


def valid_name(name):
    return (isinstance(name, str) and bool(name) and not name.endswith((" ", "."))
            and not NAME_INVALID.search(name) and not PureWindowsPath(name).is_reserved())


def folder_name(name):
    if not valid_name(name) or ignored(name):
        raise WorkspaceError(400, "请输入合法的单层文件夹名称")
    return name


def path_key(path):
    return os.path.normcase(str(path)).replace("\\", "/")


def known_link(info):
    return (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def info_at(path):
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def checked_path(base, parts, *, hidden=False):
    path = base
    for part in parts:
        if not valid_name(part) or (not hidden and ignored(part)):
            raise WorkspaceError(400, "路径包含无效名称或工作空间内部文件")
        path = path / part
        info = info_at(path)
        if info is not None and (known_link(info) or path_key(path.resolve()) != path_key(path)):
            raise WorkspaceError(400, "工作空间路径不可通过链接或别名访问")
    return path


def root_path(value):
    if not isinstance(value, (str, os.PathLike)):
        raise WorkspaceError(400, "请选择本机的完整项目路径")
    path = Path(value)
    if (not path.is_absolute() or (os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", path.drive))
            or any(not valid_name(part) or part.casefold() == INTERNAL for part in path.parts[1:])):
        raise WorkspaceError(400, "请选择本机的完整项目路径")
    path = path.resolve()
    if (os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", path.drive)
            or any(part.casefold() == INTERNAL for part in path.parts[1:])):
        raise WorkspaceError(400, "请选择本机的完整项目路径")
    return path


def relative_parts(value):
    if not isinstance(value, str) or "\\" in value:
        raise WorkspaceError(400, "请使用正斜杠分隔的项目相对路径")
    return value.split("/") if value else []


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    pending = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    try:
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


@contextmanager
def file_lock(path, *, timeout=None):
    """Hold a stable lock file across process exits and multiple server threads."""
    with _LOCKS_GUARD:
        key = path_key(path)
        lock = _LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _LOCKS[key] = lock
    deadline = monotonic() + timeout if timeout is not None else None
    if not (lock.acquire() if timeout is None else lock.acquire(timeout=timeout)):
        raise WorkspaceError(409, f"等待文件锁超时：{path.name}")
    try:
        with path.open("a+b") as stream:
            if os.name != "nt" and deadline is None:
                fcntl.flock(stream, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        if os.name == "nt":
                            stream.seek(0)
                            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as exc:
                        if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                            raise
                        if deadline is not None and monotonic() >= deadline:
                            raise WorkspaceError(409, f"等待文件锁超时：{path.name}") from exc
                        sleep(0.05)
            try:
                yield
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)
    finally:
        lock.release()


def hide_directory(path):
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)
        except (AttributeError, OSError):
            pass


def publish_directory(source, target):
    """Move a complete directory into place without replacing another writer's."""
    if os.name == "nt":
        source.rename(target)
    elif sys.platform.startswith("linux"):
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), target)
    elif sys.platform == "darwin":
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        if rename(os.fsencode(source), os.fsencode(target), 4):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), target)
    else:
        raise WorkspaceError(500, "当前系统不支持归档目录的原子发布")


def kind_of(path, info):
    if stat.S_ISDIR(info.st_mode):
        return "folder"
    if not stat.S_ISREG(info.st_mode):
        return None
    suffix = path.suffix.lower()
    return ("model" if suffix == ".3dm" else "script" if suffix in gh_archive.FORMATS else "image" if suffix in IMAGES
            else "text" if suffix in TEXTS else "file")


def file_info(info):
    return {"size": info.st_size if info else None,
            "mtime": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat() if info else None}


def visible_entries(folder):
    for path in folder.iterdir():
        if not ignored(path.name) and valid_name(path.name):
            info = info_at(path)
            if info is not None and not known_link(info) and kind_of(path, info):
                yield path, info


def read_text(path):
    with path.open("rb") as stream:
        content = stream.read(MAX_TEXT + 1)
        truncated = len(content) > MAX_TEXT
        data = content[:MAX_TEXT]
        info = os.fstat(stream.fileno())
    # Incremental decoding tolerates a multibyte character split at the cap.
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = getincrementaldecoder(encoding)().decode(data, final=not truncated)
            break
        except UnicodeError:
            continue
    else:
        text = data.decode("utf-8-sig", errors="replace")
    return {**file_info(info), "truncated": truncated, "content": text}


def milestone_summary(milestone):
    return {"script_count": 0, **{key: value for key, value in milestone.items()
                                if key not in ("models", "scripts")}}


def head_record(state):
    return next(row for row in state["versions"] if row["version_id"] == state["head"])
