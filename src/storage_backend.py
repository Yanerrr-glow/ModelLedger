"""Pluggable snapshot storage backends: prefer bare Git store, fall back to local files."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import BinaryIO, Callable
from uuid import uuid4

if __package__:
    from .staging_lease import leased_directory, lease_subprocess_kwargs
else:
    from staging_lease import leased_directory, lease_subprocess_kwargs


STORAGE_AUTO = "auto"
STORAGE_GIT = "git"
STORAGE_LOCAL = "local"
ZERO_OID = "0" * 40
_OID_RE = re.compile(r"[0-9a-f]{40}\Z")
_VERSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_BLOB_GIT_OPTIONS = ("-c", "core.bigFileThreshold=1m", "-c", "pack.compression=1")
_GIT_TIMEOUT_SECONDS = 60
# Allow for blob transfers as slow as 8 MiB/s, with the usual startup allowance.
_BLOB_BYTES_PER_SECOND = 8 * 1024 * 1024


def _blob_timeout_seconds(size_bytes: int) -> int:
    transfer_seconds = (size_bytes + _BLOB_BYTES_PER_SECOND - 1) // _BLOB_BYTES_PER_SECOND
    return _GIT_TIMEOUT_SECONDS + transfer_seconds


class StorageBackendError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitStagedCommit:
    commit_oid: str
    blob_oid: str
    tree_oid: str
    version_id: str
    parent_commit: str | None
    refs_committed: bool
    created_objects: tuple[Path, ...]
    previous_main: str | None = None
    pending_ref: str | None = None


def _subprocess_kwargs():
    kwargs = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def _clean_git_env(extra=None):
    # Isolate from all inherited GIT_* env vars, system config, and global user gitconfig.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_DEFAULT_HASH"] = "sha1"
    if extra:
        env.update(extra)
    return env


def _chmod_and_retry(func, path, exc):
    if isinstance(exc, PermissionError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
        return
    raise exc


def remove_tree(path: Path):
    if path.exists():
        shutil.rmtree(path, onexc=_chmod_and_retry)


def _validate_oid(value: str, label: str) -> str:
    if not isinstance(value, str) or not _OID_RE.fullmatch(value):
        raise StorageBackendError(f"无效的 Git {label} 对象 ID：{value!r}")
    return value


def _validate_version_id(version_id: str) -> str:
    if (
        not isinstance(version_id, str)
        or not _VERSION_ID_RE.fullmatch(version_id)
        or ".." in version_id
        or version_id.endswith(".")
        or version_id.endswith(".lock")
    ):
        raise StorageBackendError(f"无效的版本引用名：{version_id!r}")
    return version_id


def _sanitize_ident(text: str) -> str:
    cleaned = " ".join(
        str(text or "ModelLedger").replace("\r", " ").replace("\n", " ").replace("<", "").replace(">", "").split()
    )
    return cleaned or "ModelLedger"


def _unix_timestamp(timestamp_iso: str) -> int:
    try:
        dt = datetime.fromisoformat(timestamp_iso)
    except ValueError:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def git_available(git_bin=None) -> str | None:
    """Return usable git executable path, or None if git is unavailable."""
    if git_bin is not None:
        candidate = str(git_bin).strip()
        if not candidate:
            return None
        path = Path(candidate)
        exe = str(path) if path.is_file() else shutil.which(candidate)
    else:
        exe = shutil.which("git")
    if not exe:
        return None
    try:
        result = subprocess.run(
            [exe, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_clean_git_env(),
            timeout=10,
            **_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return exe if result.returncode == 0 else None


def resolve_storage_backend(mode=None, *, git_bin=None) -> tuple[str, str | None]:
    """Resolve storage mode ('auto' | 'git' | 'local') to an active backend and git path."""
    raw = os.environ.get("MODELLEDGER_STORAGE", STORAGE_AUTO) if mode is None else mode
    normalized = str(raw).strip().lower()
    if normalized == STORAGE_LOCAL:
        return STORAGE_LOCAL, None
    if normalized == STORAGE_AUTO:
        exe = git_available(git_bin)
        return (STORAGE_GIT, exe) if exe else (STORAGE_LOCAL, None)
    if normalized == STORAGE_GIT:
        exe = git_available(git_bin)
        if not exe:
            raise StorageBackendError("未找到可用的 git，无法启用 git 存储后端")
        return STORAGE_GIT, exe
    raise StorageBackendError(f"不支持的存储后端模式：{raw}")


class GitSnapshotStore:
    """Bare Git repository under `<ledger_root>/gitstore.git` storing immutable snapshots.

    Mutating methods (`init_store`, `stage_commit`, `rollback`) expect the caller
    to hold the ledger transaction lock so no concurrent writer shares staged objects.
    """

    def __init__(self, ledger_root: Path, git_bin=None):
        self.ledger_root = Path(ledger_root).resolve()
        self.git_dir = self.ledger_root / "gitstore.git"
        self.git_bin = git_bin

    def _require_git(self) -> str:
        exe = git_available(self.git_bin)
        if not exe:
            raise StorageBackendError("未找到可用的 git，无法访问 git 存储后端")
        return exe

    def _run(
        self,
        args: list[str],
        *,
        data: bytes | None = None,
        stdout: int | BinaryIO = subprocess.PIPE,
        git_dir: Path | None = None,
        use_git_dir: bool = True,
        env_extra: dict[str, str] | None = None,
        check: bool = True,
        timeout: int = _GIT_TIMEOUT_SECONDS,
        child_options: dict | None = None,
    ) -> subprocess.CompletedProcess:
        exe = self._require_git()
        target_dir = self.git_dir if git_dir is None else git_dir
        cmd = [exe]
        if use_git_dir:
            cmd.extend(["-c", f"safe.directory={target_dir.as_posix()}", "--git-dir", str(target_dir)])
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                input=data,
                stdin=subprocess.DEVNULL if data is None else None,
                stdout=stdout,
                stderr=subprocess.PIPE,
                env=_clean_git_env(env_extra),
                timeout=timeout,
                **(child_options or {}),
                **_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise StorageBackendError(f"执行 git 命令失败：{exc}") from exc
        if check and proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise StorageBackendError(f"git {' '.join(args)} 失败：{err or proc.returncode}")
        return proc

    def _object_path(self, oid: str) -> Path:
        return self.git_dir / "objects" / oid[:2] / oid[2:]

    def _stage_blob(self, candidate: Path, expected_blob: str, created_objects: list[Path]) -> None:
        objects_dir = self.git_dir / "objects"
        with leased_directory(objects_dir, ".blob-") as quarantine:
            # Both the input and the quarantine must survive a killed parent.
            with lease_subprocess_kwargs(quarantine, candidate.parent) as options:
                proc = self._run(
                    [*_BLOB_GIT_OPTIONS, "hash-object", "-w", "--no-filters", "--", str(candidate.absolute())],
                    child_options=options, timeout=_blob_timeout_seconds(candidate.stat().st_size),
                    env_extra={
                        "GIT_OBJECT_DIRECTORY": str(quarantine),
                        "GIT_ALTERNATE_OBJECT_DIRECTORIES": json.dumps(objects_dir.as_posix(), ensure_ascii=False),
                    },
                )
            if proc.stdout.strip() != expected_blob.encode("ascii"):
                raise StorageBackendError("git blob 对象哈希不一致")
            # Git streams large files into a pack. Install the index last, so
            # readers never discover a partial pack. An existing object found
            # via alternates can leave the quarantine empty.
            staged = quarantine / expected_blob[:2] / expected_blob[2:]
            files = [staged] if staged.is_file() else []
            for pack in (quarantine / "pack").glob("pack-*.pack"):
                files.append(pack)
                rev = pack.with_suffix(".rev")
                if rev.exists():
                    files.append(rev)
                files.append(pack.with_suffix(".idx"))
            for source in files:
                target = objects_dir / source.relative_to(quarantine)
                if not target.exists():
                    target.parent.mkdir(exist_ok=True)
                    source.rename(target)
                    created_objects.append(target)

    def _validate_existing_repo(self, target_dir: Path) -> None:
        proc = self._run(["rev-parse", "--is-bare-repository"], git_dir=target_dir, check=False)
        if proc.returncode != 0 or proc.stdout.strip() != b"true":
            detail = proc.stderr.decode("utf-8", errors="replace").strip()
            raise StorageBackendError(f"无效的 git 存储目录：{target_dir}" + (f"（{detail}）" if detail else ""))
        fmt = self._run(["rev-parse", "--show-object-format"], git_dir=target_dir, check=False)
        if fmt.returncode == 0 and fmt.stdout.strip() != b"sha1":
            raise StorageBackendError(
                f"不支持的 git 对象格式：{fmt.stdout.decode('utf-8', errors='replace').strip()}"
            )

    def init_store(self) -> None:
        """Atomically initialize bare repo `<ledger_root>/gitstore.git` if absent."""
        if self.git_dir.exists():
            self._validate_existing_repo(self.git_dir)
            return
        self._require_git()
        staging = self.ledger_root / f".gitstore-init-{uuid4().hex}"
        try:
            self._run(["init", "--bare", "--template=", str(staging)], use_git_dir=False)
            self._run(["symbolic-ref", "HEAD", "refs/heads/main"], git_dir=staging)
            self._run(["config", "core.logAllRefUpdates", "false"], git_dir=staging)
            self._run(["config", "gc.auto", "0"], git_dir=staging)
            self._run(["config", "core.quotePath", "false"], git_dir=staging)
            self._run(["config", "core.hooksPath", os.devnull], git_dir=staging)
            self._validate_existing_repo(staging)
            try:
                staging.rename(self.git_dir)
            except FileExistsError:
                remove_tree(staging)
                self._validate_existing_repo(self.git_dir)
        except Exception:
            if staging.exists():
                try:
                    remove_tree(staging)
                except OSError:
                    pass
            raise

    def cleanup_store(self) -> None:
        remove_tree(self.git_dir)

    @staticmethod
    def history_hash(versions):
        """Bind the full ordered formal history, independent of local checkpoints and HEAD."""
        digest = hashlib.sha256()
        for key, row in versions.items():
            if row.get("kind") == "checkpoint" and not row.get("git_commit"):
                continue
            # _read supplies the default kind for older repositories.
            normalized = {"kind": "version", **row}
            digest.update(json.dumps([key, normalized], sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii"))
            digest.update(b"\n")
        return "history-v2-" + digest.hexdigest()

    @staticmethod
    def _pending_ref(version, previous, commit, state_hash):
        # Bind the intent to publication order, independent of the branch parent.
        token = hashlib.sha256(f"{version}:{previous}:{commit}:{state_hash}".encode("ascii")).hexdigest()
        return f"refs/modelledger/pending/{version}-{token}"

    def finish_publish(self, staged):
        if staged.pending_ref:
            self._run(["update-ref", "--no-deref", "-d", staged.pending_ref, staged.commit_oid])

    def recover_publish(self, state_path: Path):
        """Called under transaction.lock. Never infer ownership from commit ancestry."""
        self._validate_existing_repo(self.git_dir)
        rows = self._run(["for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                          "refs/modelledger/pending/"])
        if rows.stderr:
            raise StorageBackendError("Git 待发布引用异常，保留现场，请人工核对")
        lines = rows.stdout.decode("utf-8").splitlines()
        if not lines:
            return
        if len(lines) != 1 or len(lines[0].split()) != 2:
            raise StorageBackendError("Git 待发布引用不唯一或异常，请人工核对")
        pending, commit = lines[0].split()
        version, _, token = pending.rsplit("/", 1)[-1].rpartition("-")
        _validate_version_id(version)
        _validate_oid(commit, "pending")
        if not re.fullmatch(r"[0-9a-f]{64}", token) or pending != f"refs/modelledger/pending/{version}-{token}":
            raise StorageBackendError("待发布标记格式异常，请人工核对")
        try:
            raw = state_path.read_bytes()
        except FileNotFoundError:
            raw = None
        state = json.loads(raw) if raw is not None else {"versions": {}}
        versions = state["versions"]
        if raw is not None and state.get("storage_backend") != STORAGE_GIT:
            raise StorageBackendError("待发布标记与账本后端不符，请人工核对")
        version_ref = f"refs/modelledger/versions/{version}"
        if version in versions:
            if versions[version].get("git_commit") != commit:
                raise StorageBackendError("已发布版本与待发布引用不符，请人工核对")
            # State replacement succeeded. Only retire the marker.
            ops = f"verify refs/heads/main {commit}\nverify {version_ref} {commit}"
        else:
            previous = next((v["git_commit"] for v in reversed(versions.values())
                             if v.get("git_commit")), ZERO_OID)
            _validate_oid(previous, "previous_main")
            # A v1 token can only match the original exact bytes. No inference of
            # v1 history from a changed ledger. The v2 hash has a separate domain.
            hashes = (self.history_hash(versions), hashlib.sha256(raw).hexdigest()) if raw is not None else ("init",)
            if not any(pending == self._pending_ref(version, previous, commit, value) for value in hashes):
                raise StorageBackendError("账本已变化，拒绝自动撤回 Git 引用，请人工核对")
            main = (f"delete refs/heads/main {commit}" if previous == ZERO_OID
                    else f"update refs/heads/main {previous} {commit}")
            ops = f"{main}\ndelete {version_ref} {commit}"
        txn = f"start\n{ops}\ndelete {pending} {commit}\ncommit\n".encode("ascii")
        if self._run(["update-ref", "--no-deref", "--stdin"], data=txn, check=False).returncode:
            raise StorageBackendError("Git 引用已变化，保留数据，请人工核对 main 与版本引用")

    def stage_commit(
        self,
        candidate: Path,
        *,
        version_id: str,
        owner: str,
        message: str,
        timestamp_iso: str,
        parent_commit: str | None,
        previous_main: str | None = None,
        expected_blob: str | None = None,
        state_hash: str | None = None,
        before_refs: Callable[[], None] | None = None,
    ) -> GitStagedCommit:
        """Write immutable blob/tree/commit into gitstore.git and update refs in one CAS transaction."""
        _validate_version_id(version_id)
        if parent_commit is not None:
            _validate_oid(parent_commit, "parent_commit")
        if not self.git_dir.is_dir():
            raise StorageBackendError(f"git 存储目录缺失：{self.git_dir}")
        self._validate_existing_repo(self.git_dir)
        if parent_commit is not None:
            parent_check = self._run(["cat-file", "-e", f"{parent_commit}^{{commit}}"], check=False)
            if parent_check.returncode != 0:
                raise StorageBackendError(f"父提交不存在于 git 存储中：{parent_commit}")

        entry_name = f"model{candidate.suffix}"
        if any(ch in entry_name for ch in ("/", "\\", "\n", "\r", "\0", "\t")):
            raise StorageBackendError(f"快照后缀无效：{candidate.suffix}")

        if expected_blob is None:
            with candidate.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                digest = hashlib.sha1(f"blob {size}\0".encode("ascii"))
                expected_blob = hashlib.file_digest(stream, lambda: digest).hexdigest()
        else:
            _validate_oid(expected_blob, "blob")
        created_objects: list[Path] = []
        commit_oid = ""
        blob_oid = ""
        tree_oid = ""
        pending_ref = None
        refs_attempted = False
        refs_committed = False
        try:
            self._stage_blob(candidate, expected_blob, created_objects)
            blob_oid = expected_blob

            tree_body = f"100644 {entry_name}\0".encode("utf-8") + bytes.fromhex(blob_oid)
            expected_tree = hashlib.sha1(f"tree {len(tree_body)}\0".encode("ascii") + tree_body).hexdigest()
            tree_path = self._object_path(expected_tree)
            tree_existed = tree_path.exists()
            tree_input = f"100644 blob {blob_oid}\t{entry_name}\n".encode("utf-8")
            tree_oid = self._run(["mktree"], data=tree_input).stdout.decode("ascii").strip()
            if tree_oid != expected_tree:
                raise StorageBackendError("git tree 对象哈希不一致")
            if not tree_existed and tree_path.exists():
                created_objects.append(tree_path)

            ident = _sanitize_ident(owner)
            ts = _unix_timestamp(timestamp_iso)
            clean_message = str(message).replace("\r\n", "\n").replace("\r", "\n")
            commit_lines = [f"tree {tree_oid}"]
            if parent_commit:
                commit_lines.append(f"parent {parent_commit}")
            commit_lines.append(f"author {ident} <modelledger@local> {ts} +0000")
            commit_lines.append(f"committer {ident} <modelledger@local> {ts} +0000")
            commit_lines.append("")
            commit_lines.append(f"{version_id}: {clean_message}")
            commit_raw = "\n".join(commit_lines).encode("utf-8")
            expected_commit = hashlib.sha1(f"commit {len(commit_raw)}\0".encode("ascii") + commit_raw).hexdigest()
            commit_path = self._object_path(expected_commit)
            commit_existed = commit_path.exists()
            commit_oid = self._run(
                ["hash-object", "-t", "commit", "-w", "--stdin"], data=commit_raw
            ).stdout.decode("ascii").strip()
            if commit_oid != expected_commit:
                raise StorageBackendError("git commit 对象哈希不一致")
            if not commit_existed and commit_path.exists():
                created_objects.append(commit_path)

            old_ref = _validate_oid(previous_main or parent_commit or ZERO_OID, "previous_main")
            if state_hash is not None:
                pending_ref = self._pending_ref(version_id, old_ref, commit_oid, state_hash)
            witness = f"create {pending_ref} {commit_oid}\n" if pending_ref else ""
            txn = (
                "start\n"
                f"update refs/heads/main {commit_oid} {old_ref}\n"
                f"create refs/modelledger/versions/{version_id} {commit_oid}\n"
                f"{witness}commit\n"
            ).encode("ascii")
            if before_refs is not None:
                before_refs()
            refs_attempted = True
            self._run(["update-ref", "--no-deref", "--stdin"], data=txn)
            refs_committed = True
            return GitStagedCommit(
                commit_oid=commit_oid,
                blob_oid=blob_oid,
                tree_oid=tree_oid,
                version_id=version_id,
                parent_commit=parent_commit,
                previous_main=previous_main,
                refs_committed=True, pending_ref=pending_ref,
                created_objects=tuple(created_objects),
            )
        except Exception as exc:
            # A lost subprocess response can mean the transaction already committed.
            # Preserve its objects until recovery can inspect the witness.
            if refs_attempted and pending_ref:
                raise StorageBackendError(
                    "Git 发布未确认，已保留对象。请重试，若仍失败请核对 main、版本引用和账本，"
                    f"无发布标记的旧仓不会自动撤回引用。{exc}"
                ) from exc
            rollback_target = GitStagedCommit(
                commit_oid=commit_oid,
                blob_oid=blob_oid,
                tree_oid=tree_oid,
                version_id=version_id,
                parent_commit=parent_commit,
                previous_main=previous_main,
                refs_committed=refs_committed,
                created_objects=tuple(created_objects),
            )
            try:
                self.rollback(rollback_target)
            except Exception:
                pass
            raise

    def rollback(self, staged: GitStagedCommit) -> None:
        """Atomically revert refs only if still pointing at `staged.commit_oid`, then prune staged objects."""
        if not self.git_dir.is_dir():
            return
        refs_reverted = not staged.refs_committed
        if staged.refs_committed and _OID_RE.fullmatch(staged.commit_oid):
            _validate_version_id(staged.version_id)
            version_ref = f"refs/modelledger/versions/{staged.version_id}"
            previous = staged.previous_main or staged.parent_commit
            if previous is None:
                main_op = f"delete refs/heads/main {staged.commit_oid}"
            else:
                _validate_oid(previous, "previous_main")
                main_op = f"update refs/heads/main {previous} {staged.commit_oid}"
            witness = f"delete {staged.pending_ref} {staged.commit_oid}\n" if staged.pending_ref else ""
            txn = f"start\ndelete {version_ref} {staged.commit_oid}\n{main_op}\n{witness}commit\n".encode("ascii")
            proc = self._run(["update-ref", "--no-deref", "--stdin"], data=txn, check=False)
            refs_reverted = proc.returncode == 0
            if refs_reverted:
                for rel in ("refs/modelledger/versions", "refs/modelledger"):
                    folder = self.git_dir / rel
                    if folder.is_dir():
                        try:
                            folder.rmdir()
                        except OSError:
                            pass
        if not refs_reverted:
            return
        for obj_path in reversed(staged.created_objects):
            if obj_path.exists():
                try:
                    os.chmod(obj_path, stat.S_IWRITE | stat.S_IREAD)
                    obj_path.unlink(missing_ok=True)
                except OSError:
                    pass
            # Only loose-object fanout directories are created on demand.
            if obj_path.parent.name != "pack":
                try:
                    obj_path.parent.rmdir()
                except OSError:
                    pass

    def restore_blob(self, blob_oid: str, target: Path, expected_sha256: str) -> None:
        """Materialize a verified blob from gitstore.git to `target` atomically."""
        _validate_oid(blob_oid, "blob")
        size = self._run(["cat-file", "-s", blob_oid]).stdout.strip()
        if not size.isdigit():
            raise StorageBackendError(f"无法读取 Git 快照对象大小：{blob_oid}")
        timeout = _blob_timeout_seconds(int(size))
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = target.with_name(f".restore-{uuid4().hex}.tmp")
        created_pending = False
        try:
            with pending.open("x+b") as stream:
                created_pending = True
                self._run([*_BLOB_GIT_OPTIONS, "cat-file", "blob", blob_oid], stdout=stream, timeout=timeout)
                stream.seek(0)
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != expected_sha256:
                    raise StorageBackendError(f"Git 快照对象 SHA-256 不符：{blob_oid}")
                os.fsync(stream.fileno())
            os.replace(pending, target)
            created_pending = False
        finally:
            if created_pending:
                try:
                    pending.unlink(missing_ok=True)
                except OSError:
                    pass

    def verify_objects(self, commit_oid: str, blob_oid: str) -> bool:
        """Return True iff both commit and blob objects exist in gitstore.git."""
        _validate_oid(commit_oid, "commit")
        _validate_oid(blob_oid, "blob")
        if not self.git_dir.is_dir():
            return False
        c = self._run(["cat-file", "-e", f"{commit_oid}^{{commit}}"], check=False)
        b = self._run(["cat-file", "-e", f"{blob_oid}^{{blob}}"], check=False)
        return c.returncode == 0 and b.returncode == 0
