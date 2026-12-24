"""Local repository transactions over a host-supplied native model adapter."""

from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Callable, Literal, Protocol
from uuid import uuid4

if os.name == "nt":
    import msvcrt
else:
    import fcntl

if __package__:
    from .staging_lease import cleanup_abandoned, leased_directory
    from .storage_backend import (
        GitSnapshotStore, STORAGE_AUTO, STORAGE_GIT, STORAGE_LOCAL,
        StorageBackendError, git_available, resolve_storage_backend,
    )
else:
    from staging_lease import cleanup_abandoned, leased_directory
    from storage_backend import (
        GitSnapshotStore, STORAGE_AUTO, STORAGE_GIT, STORAGE_LOCAL,
        StorageBackendError, git_available, resolve_storage_backend,
    )


COLLABORATION_PESSIMISTIC = "pessimistic"
COLLABORATION_OPTIMISTIC = "optimistic"
CollaborationModel = Literal["pessimistic", "optimistic"]


@dataclass(frozen=True)
class Container:
    container_id: str
    name: str
    path: str


@dataclass(frozen=True)
class Impact:
    affected: Mapping[str, list[str]]
    blockers: list[str]


@dataclass(frozen=True)
class Comparison:
    head_equals_base: bool
    head_equals_work: bool
    details: list[str]


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _PreparedRecord:
    candidate: Path
    digest: str
    publish: Callable | None


class Adapter(Protocol):
    """Read inputs without modifying them. Only apply may write its output."""

    def containers(self, snapshot: Path) -> list[Container]: ...
    def inspect(self, baseline: Path, work: Path) -> Impact: ...
    def compare(self, baseline: Path, work: Path, head: Path, container_id: str) -> Comparison: ...
    def apply(self, work: Path, head: Path, container_id: str, output: Path) -> None:
        """Write and reopen-validate a new output. Remove it if apply fails."""
        ...


class ScopeAdapter(Adapter, Protocol):
    def logical_resources(self, snapshot: Path) -> list[Container]: ...
    def compare_scope(self, baseline: Path, work: Path, head: Path, scope: list[str]) -> Comparison: ...
    def apply_scope(self, work: Path, head: Path, scope: list[str], output: Path) -> None: ...


class CheckableAdapter(Adapter, Protocol):
    def check(self, candidate: Path, *, baseline: Path, head: Path, scope: list[str]) -> CheckResult:
        """Inspect the merged candidate and its dependencies using read-only inputs."""
        ...


class LedgerError(RuntimeError):
    pass


class LedgerConflict(LedgerError):
    pass


class LedgerBlocked(LedgerError):
    pass


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _publication_digests(path, git):
    """Bind Git's expected object ID to the same bytes verified before publication."""
    if path.is_symlink() or not path.is_file():
        raise LedgerError("候选快照路径无效")
    if not git:
        return sha256(path), None
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        blob = hashlib.sha1(f"blob {size}\0".encode("ascii"))
        digest = hashlib.sha256()
        buffer = memoryview(bytearray(min(size + 1, 1024 * 1024)))
        while count := stream.readinto(buffer):
            block = buffer[:count]
            digest.update(block)
            blob.update(block)
    return digest.hexdigest(), blob.hexdigest()


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def scope_fields(items):
    paths = {item["id"]: item["path"] for item in items}
    return {"scope": list(paths), "scope_paths": paths, "scope_items": items,
            "container_id": items[0]["id"], "container_path": "、".join(paths.values()),
            "includes_structure": any(item["kind"] == "structure" for item in items)}


class Ledger:
    def __init__(self, root: Path, adapter: Adapter, *, version_cache=None, storage=None, git_bin=None):
        self.root = root.resolve()
        self.adapter = adapter
        self.state_path = self.root / "state.json"
        self.version_cache = version_cache
        self.storage_mode = storage
        self.git_bin = git_bin

    def _pending_publish(self):
        git = self.root / "gitstore.git"
        pending = git / "refs/modelledger/pending"
        try:
            if any(pending.iterdir()):
                return True
        except FileNotFoundError:
            pass
        # Legacy packed repositories remain readable offline when no intent exists.
        try:
            with (git / "packed-refs").open("rb") as refs:
                return any(b" refs/modelledger/pending/" in line for line in refs)
        except FileNotFoundError:
            return False

    def _recover_publish(self, *, required):
        """Under transaction.lock, reads and checkpoints can continue with a warning."""
        try:
            if self._pending_publish():
                self._git_store().recover_publish(self._repo_path("state.json"))
        except (StorageBackendError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            warning = f"Git 中断恢复失败，暂不能提交正式版本。已保留数据。{exc}"
            if required:
                raise LedgerBlocked(warning) from exc
            return warning
        return None

    def _git_store(self):
        return GitSnapshotStore(self.root, git_bin=self.git_bin)

    def _repo_path(self, path, directory=None):
        parent = self.root / directory if directory else self.root
        path = self.root / path
        if parent.resolve() != parent or path.parent != parent or path.resolve().parent != parent or path.is_symlink():
            raise LedgerError("仓库文件路径无效")
        return path

    @contextmanager
    def _locked(self):
        # Keep the lock inode stable. The OS releases the lock if a process exits.
        with self._repo_path("transaction.lock").open("a+b") as stream:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                cleanup_abandoned(self.root, "stage-")
                cleanup_abandoned(self.root / "gitstore.git" / "objects", ".blob-")
                yield
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _read(self):
        state = json.loads(self._repo_path("state.json").read_text(encoding="utf-8"))
        for version in state["versions"].values():
            version.setdefault("kind", "version")
        for row in state["checkouts"].values():
            if "scope" not in row:
                path = row["container_path"]
                row.update(scope_fields([{"id": row["container_id"], "name": path.rsplit("::", 1)[-1],
                                          "path": path, "kind": "container"}]))
        return state

    @contextmanager
    def _staging(self, *names):
        # Inherit the repository ACL so a separate host process can use the files.
        with leased_directory(self.root, "stage-") as folder:
            yield tuple(folder / name for name in names)

    def _save(self, state):
        state["schema"] = 2
        # HEAD, version/request record and lock release become visible together.
        pending = self.root / f"state-{uuid4().hex}.pending"
        try:
            with pending.open("x", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self.state_path)
        finally:
            pending.unlink(missing_ok=True)

    def _public(self, record, field):
        return {**record, field: str(self.root / record[field])}

    def _version_path(self, record):
        if record.get("expired"):
            raise LedgerBlocked("检查点已清理，仅保留历史位置")
        path = self._repo_path(record["snapshot"], "snapshots")
        try:
            digest = sha256(path)
        except FileNotFoundError as exc:
            blob_oid = record.get("git_blob")
            if blob_oid:
                try:
                    self._git_store().restore_blob(blob_oid, path, record["sha256"])
                    digest = sha256(path)
                except (StorageBackendError, OSError) as restore_exc:
                    raise LedgerError(
                        f'快照缺失 {record["version_id"]}: {path}（Git 恢复失败：{restore_exc}）'
                    ) from restore_exc
            else:
                raise LedgerError(f'快照缺失 {record["version_id"]}: {path}') from exc
        if digest != record["sha256"]:
            raise LedgerError(f'快照 SHA-256 不符 {record["version_id"]}: {path}')
        return path

    def _containers(self, snapshot):
        return self._validated_containers(self.adapter.containers(snapshot))

    @staticmethod
    def _validated_containers(available):
        ids = [row.container_id for row in available]
        if any(not isinstance(key, str) or not key.strip() for key in ids) or len(set(ids)) != len(ids):
            raise LedgerError("宿主返回空或重复的容器 ID")
        return available

    def _prepare_version(self, candidate, *, checkpoint=None):
        prepare = getattr(self.adapter, "prepare_version", None)
        promote = getattr(self.adapter, "prepare_promotion", None) if checkpoint is not None else None
        combined = None
        if self.version_cache:
            if callable(promote):
                combined = promote(candidate, self.version_cache, checkpoint)
            elif callable(prepare):
                combined = prepare(candidate, self.version_cache)
        if combined is None:
            self._containers(candidate)
            return self.version_cache
        containers, publish = combined
        self._validated_containers(containers)
        return publish

    @staticmethod
    def _scope_selectors(selectors):
        if isinstance(selectors, str):
            selectors = [selectors]
        elif isinstance(selectors, (list, tuple, set)):
            unordered = isinstance(selectors, set)
            selectors = list(selectors)
            if unordered and all(isinstance(selector, str) for selector in selectors):
                selectors.sort()
        else:
            raise LedgerError("请选择一个或多个容器")
        if any(not isinstance(selector, str) or not selector.strip() for selector in selectors):
            raise LedgerError("容器选择不能为空")
        return selectors

    def _resolve_scope(self, snapshot, selectors, include_structure):
        selectors = self._scope_selectors(selectors)
        if include_structure:
            selectors.append("layer_structure")
        if not selectors:
            raise LedgerError("请选择一个或多个容器")

        logical_resources = getattr(self.adapter, "logical_resources", None)
        logical = logical_resources(snapshot) if logical_resources else []
        available = self._containers(snapshot) + logical
        ids = [row.container_id for row in available]
        if any(not key.strip() for key in ids) or len(set(ids)) != len(ids):
            raise LedgerError("宿主返回空或重复的资源 ID")
        structure_ids = {row.container_id for row in logical}
        items = {}
        for selector in selectors:
            matches = [row for row in available if row.container_id == selector]
            if not matches:
                for field in ("container_id", "path", "name"):
                    matches = [row for row in available
                               if getattr(row, field).casefold() == selector.casefold()]
                    if matches:
                        break
            if len(matches) != 1:
                raise LedgerError(f"容器未找到或选择有歧义，请使用稳定 ID {selector}")
            row = matches[0]
            items[row.container_id] = {"id": row.container_id, "name": row.name, "path": row.path,
                                       "kind": "structure" if row.container_id in structure_ids else "container"}
        return list(items.values())

    @staticmethod
    def _check_scope_locks(state, items, *, exclude=None):
        for checkout_id, row in state["checkouts"].items():
            if checkout_id == exclude:
                continue
            for item in items:
                if item["id"] in row["scope"]:
                    raise LedgerConflict(f'{item["path"]} ({item["id"]}) 已由 '
                                         f'{row["owner"]} 签出，基线 {row["baseline"]}')

    def _save_with_file(self, state, path, collection, key, *, on_rollback=None):
        try:
            self._save(state)
        except Exception:
            # A failure after replace may still leave the new record visible.
            # If state cannot be read, retain the file to avoid breaking it.
            try:
                published = key in self._read()[collection]
            except FileNotFoundError:
                published = False
            except (OSError, ValueError, KeyError, TypeError):
                published = True
            if not published:
                path.unlink(missing_ok=True)
                if on_rollback is not None:
                    try:
                        on_rollback()
                    except Exception:
                        pass
            raise

    @staticmethod
    def _lineage(state, key):
        points, seen = [], set()
        while key:
            if key in seen or key not in state["versions"]:
                raise LedgerConflict("版本树存在环或父节点缺失")
            seen.add(key)
            row = state["versions"][key]
            if row.get("kind") != "checkpoint":
                return row, points
            points.append(row)
            key = row["parent_id"]
        return None, points

    @staticmethod
    def _next_version(state):
        keys = set(state["versions"]).union(state.get("tombstones", ()))
        return "v" + str(1 + max(int(k.split(".")[0][1:]) for k in keys))

    @staticmethod
    def file_stamp(path):
        try:
            stat = Path(path).stat()
            return [stat.st_size, stat.st_mtime_ns, stat.st_ino]
        except (OSError, TypeError):
            return None

    def _verified_file_stamp(self, path, digest):
        if not path:
            return None
        path = Path(path)
        stamp = self.file_stamp(path)
        try:
            if stamp and sha256(path) == digest and stamp == self.file_stamp(path):
                return stamp
        except OSError:
            pass  # A missing or concurrently replaced work file stays pending for the watcher.
        return None

    def _guard_stale_disk(self, state, path):
        """Agent checkpoints come from Rhino memory. Never publish the older disk file over them."""
        stamp = state["versions"][state["head"]].get("disk_stamp")
        working = state.get("working_file")
        if (stamp and working and Path(working).resolve() == Path(path).resolve()
                and self.file_stamp(working) == stamp):
            raise LedgerBlocked(f'磁盘上的工作文件早于 {state["head"]} 的 Agent 编辑。请先在 Rhino 中保存，'
                                f'或直接从检查点提交。如要放弃这些编辑，请从更早的节点继续')

    def checkpoint(self, path, owner, request_id, message, *, source="agent-backup",
                   session=None, expected_head=None, draft=None, expected_digest=None, display_edit=False):
        self._require_request(request_id)
        path = Path(path).resolve()
        if source not in {"manual-save", "agent", "agent-backup", "restore-backup", "switch-backup"}:
            raise LedgerError("未知检查点来源")
        if draft is not None and not isinstance(draft, str):
            raise LedgerError("提交草稿须为文本")
        binding = dict(action="checkpoint", source=path, origin=source, session=session, draft=draft)
        with self._locked():
            # Give a legacy byte-bound witness a chance before changing state.
            self._recover_publish(required=False)
            state = self._read()
            replay = self._replay(state, owner, None, request_id, message, **binding)
            if replay:
                return replay
            if state["checkouts"] or (expected_head is not None and state["head"] != expected_head):
                raise LedgerBlocked("有活动签出或当前位置已变化，请核对后重试")
            if source == "manual-save" and not state.get("manual_save", True):
                raise LedgerBlocked("手动保存自动检查点已关闭")
            head = state["versions"][state["head"]]
            if source in ("agent-backup", "restore-backup"):
                self._guard_stale_disk(state, path)
            if source in ("manual-save", "agent"):
                state["watch_baseline"] = self.file_stamp(state.get("working_file"))
            if draft is not None:
                state["draft"] = draft
            binding["source"] = str(path)
            state.setdefault("requests", {})[request_id] = binding
            with self._staging(f"checkpoint{path.suffix}") as (candidate,):
                digest = self._freeze(path, candidate, expected_digest)
                if source == "manual-save" and state["watch_baseline"] != self.file_stamp(path):
                    raise LedgerConflict("保存尚未完成，稍后重试")
                if digest == head["sha256"]:
                    self._version_path(head)
                    state.setdefault("reused", {})[request_id] = [owner, message, state["head"]]
                    self._save(state)
                    return {"version": self._public(head, "snapshot"), "replayed": False, "reused": True}
                base, _ = self._lineage(state, state["head"])
                prefix = base["version_id"] + "."
                ids = set(state["versions"]).union(state.get("tombstones", ()))
                key = prefix + str(1 + max((int(k[len(prefix):]) for k in ids if k.startswith(prefix)), default=0))
                name = Path("snapshots") / f"{key}-{uuid4().hex}{candidate.suffix}"
                target = self._repo_path(name, "snapshots")
                row = dict(version_id=key, parent_id=state["head"], kind="checkpoint",
                           snapshot=name.as_posix(), size=candidate.stat().st_size, sha256=digest,
                           source=source, session=session, pinned=False, absorbed_at=None, absorbed_by=None,
                           created_at=timestamp(), committer=owner, message=message,
                           request_id=request_id, checkout_id=None)
                if source == "agent":
                    row["disk_stamp"] = state["watch_baseline"]
                    if display_edit:
                        row["display_parent"] = state["head"]
                with candidate.open("rb+") as stream:
                    os.fsync(stream.fileno())
                candidate.rename(target)
                state["head"] = key
                state["versions"][key] = row
                self._save_with_file(state, target, "versions", key)
                return {"version": self._public(row, "snapshot"), "replayed": False}

    def fold_display(self, key, evidence, protected):
        """Called under the workspace lock. Never retarget a published ID to new bytes."""
        with self._locked():
            self._recover_publish(required=True)
            state = self._read()
            rows = state["versions"]
            row = rows.get(key)
            if (not row or row.get("source") != "manual-save" or state["checkouts"]
                    or row.get("expired") or row.get("display_proof")):
                return
            parent = rows.get(row["parent_id"])
            if not parent or parent.get("expired"):
                return
            for node in (parent, row):
                if node["sha256"] not in evidence:
                    return
                self._version_path(node)
            before, after = (evidence[node["sha256"]] for node in (parent, row))
            if not all(p.get(k) for p in (before, after) for k in ("model", "view", "document")):
                return
            row["display_proof"] = after
            if (before["model"] != after["model"] or before["document"] != after["document"]
                    or before["view"] == after["view"]):
                self._save(state)
                return
            row["display_parent"] = parent["version_id"]
            row["display_origin"] = before["view"]
            row["display_count"] = 1
            if not row.get("edited_at"):
                row.setdefault("original_message", row["message"])
                row["message"] = "图层显隐或排序"
            def disposable(node, child):
                vid = node["version_id"]
                return (node.get("source") == "manual-save" and node.get("kind") == "checkpoint"
                        and node.get("display_parent") == node["parent_id"]
                        and node.get("display_origin") and not node.get("expired")
                        and not any(node.get(f) for f in ("pinned", "edited_at", "branch_label", "absorbed_by"))
                        and vid not in protected and not any(v[2] == vid for v in state.get("reused", {}).values())
                        and all(r is child for r in rows.values() if r["parent_id"] == vid)
                        and not any(r is not node and r["snapshot"] == node["snapshot"] for r in rows.values()))
            if (state["head"] != key or not disposable(row, None) or not disposable(parent, row)
                    or parent.get("display_proof") != before):
                self._save(state)
                return
            # The classifier can lag several saves behind the watcher.
            remove = []
            base, child = parent, row
            while disposable(base, child):
                predecessor = rows.get(base["parent_id"])
                if not predecessor or predecessor.get("expired") or predecessor in remove:
                    break
                self._version_path(predecessor)
                remove.append(base)
                row["display_count"] += base["display_count"]
                row["display_origin"] = base["display_origin"]
                child, base = base, predecessor
            if not remove:
                self._save(state)
                return
            row["display_parent"] = row["parent_id"] = base["version_id"]
            if after["view"] == row["display_origin"]:
                state["head"] = base["version_id"]
                remove.append(row)
            for old in remove:
                vid = old["version_id"]
                state.setdefault("tombstones", {})[vid] = base["version_id"]
                state.setdefault("folded_requests", {})[old["request_id"]] = vid
                del rows[vid]
            self._save(state)
            # New graph is durable. A crash here leaves an orphan, never a dangling node.
            for old in remove:
                try:
                    self._repo_path(old["snapshot"], "snapshots").unlink(missing_ok=True)
                except OSError:
                    logging.warning("无法清理已合并的显示快照 %s", old["version_id"])

    def display_summary(self, since=None):
        """Only certify a contiguous path of proven display edits to the current HEAD."""
        with self._locked():
            if self._recover_publish(required=False):
                return {"head": self._read()["head"]}
            state = self._read()
        return self._display_summary(state, since)

    @staticmethod
    def _display_summary(state, since=None):
        rows, head = state["versions"], state["head"]
        summary = {"head": head}
        if state["checkouts"]:
            return summary
        key, seen, count = head, set(), 0
        folded = state.get("tombstones", {})
        start = folded.get(since, since) if isinstance(since, str) else None
        while key in rows and key not in seen and key != start:
            row = rows[key]
            if (row.get("expired") or not row.get("display_parent")
                    or row["display_parent"] != row["parent_id"]):
                break
            seen.add(key)
            count += row.get("display_count", 1)
            key = row["parent_id"]
        if key not in rows or rows[key].get("expired") or key in seen:
            return summary
        if count:
            summary.update(display_only_since=key, display_saves=count)
        if since and since != head and key == start and (count or since in folded):
            summary.update(display_only=True, review_required=False, review_scope="checkpoint_history")
        return summary

    def promote(self, key, owner, message):
        with self._locked():
            self._recover_publish(required=True)
            state = self._read()
            row = state["versions"].get(key)
            if state["checkouts"] or not row or row["kind"] != "checkpoint":
                raise LedgerBlocked("请选择检查点并先完成活动签出")
            path = self._version_path(row)
            keep = state["head"] if state["head"] != key else None
            state["head"] = key
            with self._staging(f"promote{path.suffix}") as (candidate,):
                self._freeze(path, candidate, row["sha256"])
                publish = self._prepare_version(candidate, checkpoint=row)
                stamp = self._verified_file_stamp(state.get("working_file"), row["sha256"]) if keep is None else None
                return self._stash(state, candidate, self._next_version(state), owner, message,
                                   uuid4().hex, preserve_head=keep, disk_stamp=row.get("disk_stamp"),
                                   candidate_digest=row["sha256"], prepared_cache=publish,
                                   verified_stamp=stamp, allow_unverified_stamp=False)

    def edit_node(self, key, owner, changes):
        with self._locked():
            self._recover_publish(required=True)
            state = self._read()
            rows = state["versions"]
            if key not in rows or not changes or changes.keys() - {"parent_id", "message", "branch_label", "pinned"}:
                raise LedgerError("节点或编辑字段无效")
            row = rows[key]
            if row.get("expired"):
                raise LedgerBlocked("检查点已清理")
            for name, value in changes.items():
                if name == "pinned":
                    if type(value) is not bool or row["kind"] != "checkpoint":
                        raise LedgerError("仅检查点支持钉住")
                elif name == "parent_id":
                    if value == row["parent_id"]:
                        continue
                    if not row["parent_id"] or value not in rows or rows[value].get("expired"):
                        raise LedgerConflict("根节点不可移动，父节点必须存在且可用")
                    seen = {key}
                    while value:
                        if value in seen:
                            raise LedgerConflict("不能形成环")
                        seen.add(value)
                        value = rows[value]["parent_id"]
                elif not isinstance(value, str):
                    raise LedgerError("说明和标签须为文本")
            if "message" in changes:
                row.setdefault("original_message", row["message"])
            if changes.get("parent_id", row["parent_id"]) != row["parent_id"]:
                row.pop("display_parent", None)
            row.update(changes, edited_at=timestamp(), edited_by=owner)
            self._save(state)

    @staticmethod
    def _retained_since(rows, parents, key):
        """Start of the retention period, or None when the checkpoint must stay."""
        row = rows[key]
        if row.get("source") == "migrated" and "." in key and not row.get("absorbed_by"):
            # Imported recovery copies are side leaves and can never be absorbed.
            return None if key in parents else row["created_at"]
        if key in parents and rows.get(row.get("absorbed_by"), {}).get("kind") == "version":
            return row.get("absorbed_at")
        return None

    def clean_checkpoints(self, protected, *, now=None):
        """Caller holds the project lock and supplies external references."""
        now = now or datetime.now(timezone.utc)
        with self._locked():
            self._recover_publish(required=True)
            state = self._read()
            rows = state["versions"]
            keep = set(protected) | {state["head"]} | {c["baseline"] for c in state["checkouts"].values()}
            parents = {r["parent_id"] for r in rows.values() if not r.get("expired")}
            cutoff = now - timedelta(days=state.get("retention_days", 7))
            due = {}
            for key, row in rows.items():
                if row["kind"] != "checkpoint" or row.get("pinned") or row.get("expired") or key in keep:
                    continue
                since = self._retained_since(rows, parents, key)
                if not since or datetime.fromisoformat(since) > cutoff:
                    continue
                path = self._repo_path(row["snapshot"], "snapshots")
                if any(other is not row and other["snapshot"] == row["snapshot"] for other in rows.values()):
                    raise LedgerBlocked("快照被多个节点共用，停止清理")
                due[key] = path
                row.update(expired=True, expired_at=timestamp())
            if due:
                self._save(state)
            for key, path in due.items():
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    rows[key].pop("expired")
                    rows[key].pop("expired_at")
                    self._save(state)
            return [key for key in due if rows[key].get("expired")]

    def _stash(self, state, candidate, version_id, owner, message, request_id=None, checkout_id=None,
               *, preserve_head=None, disk_stamp=None, candidate_digest=None, prepared_cache=None,
               verified_stamp=None, allow_unverified_stamp=True):
        # Final gate for all publishing paths, before touching the cache or Git.
        self._recover_publish(required=True)
        backend = state.get("storage_backend", STORAGE_LOCAL)
        actual, expected_blob = _publication_digests(candidate, backend == STORAGE_GIT)
        if candidate_digest is not None and actual != candidate_digest:
            raise LedgerError("发布前候选快照发生变化，请重试")
        path = Path("snapshots") / f"{version_id}-{uuid4().hex}{candidate.suffix}"
        record = {"version_id": version_id, "kind": "version", "parent_id": state["head"], "snapshot": path.as_posix(),
                  "sha256": actual,
                  "committer": owner, "message": message,
                  "request_id": request_id, "checkout_id": checkout_id, "created_at": timestamp()}
        if disk_stamp:
            record["disk_stamp"] = disk_stamp
        target = self._repo_path(path, "snapshots")
        base, absorbed = self._lineage(state, state["head"])
        for point in absorbed:
            if not point.get("absorbed_by"):
                point.update(absorbed_by=version_id, absorbed_at=record["created_at"])
        publish = prepared_cache if prepared_cache is not None else self.version_cache
        cache = publish(self.root, candidate, record) if publish else nullcontext()
        with cache:
            if candidate.is_symlink() or not candidate.is_file():
                raise LedgerError("候选快照路径无效")
            with candidate.open("rb+") as stream:
                os.fsync(stream.fileno())

            def verify_candidate():
                # Do the last full scan after writing objects but before updating
                # refs. Keep the gap between Git and state.json publication short.
                if candidate.is_symlink() or sha256(candidate) != actual:
                    raise LedgerError("发布前候选快照内容发生变化，请重试")

            staged = None
            if backend == STORAGE_GIT:
                parent_commit = base["git_commit"] if base else None
                # main tracks publication order. The commit parent follows the selected branch.
                previous = next((v["git_commit"] for v in reversed(state["versions"].values())
                                 if v.get("git_commit")), None)
                try:
                    staged = self._git_store().stage_commit(
                        candidate,
                        version_id=version_id,
                        owner=owner,
                        message=message,
                        timestamp_iso=record["created_at"],
                        parent_commit=parent_commit, previous_main=previous, expected_blob=expected_blob,
                        state_hash=GitSnapshotStore.history_hash(state["versions"]) if previous else "init",
                        before_refs=verify_candidate,
                    )
                except StorageBackendError as exc:
                    raise LedgerError(str(exc)) from exc
                record["git_commit"] = staged.commit_oid
                record["git_blob"] = staged.blob_oid
            else:
                verify_candidate()
            try:
                candidate.rename(target)
            except Exception:
                if staged is not None:
                    self._git_store().rollback(staged)
                raise
            state["head"] = preserve_head or version_id
            if not preserve_head:
                # A subsequent save during Git compression still needs a checkpoint.
                if verified_stamp is not None:
                    state["watch_baseline"] = verified_stamp
                elif allow_unverified_stamp:
                    state["watch_baseline"] = self.file_stamp(state.get("working_file"))
                state.pop("draft", None)
            state["versions"][version_id] = record
            if checkout_id is not None:
                del state["checkouts"][checkout_id]
            rollback_git = (lambda: self._git_store().rollback(staged)) if staged is not None else None
            self._save_with_file(state, target, "versions", version_id, on_rollback=rollback_git)
            if staged is not None:
                # The ledger is already durable. A leftover witness is retired on reopen.
                try:
                    self._git_store().finish_publish(staged)
                except StorageBackendError:
                    logging.getLogger(__name__).warning("账本已保存，Git 发布标记待重试", exc_info=True)
        return self._public(record, "snapshot")

    @staticmethod
    def _freeze(source, candidate, expected_digest=None):
        # A caller may already have read the source (watcher, checkpoint or optimistic
        # commit). Always verify the actual destination and re-read the live source.
        before = source.stat()
        with source.open("rb") as src, candidate.open("xb") as dst:
            copied = hashlib.sha256() if expected_digest is None else None
            buffer = memoryview(bytearray(min(before.st_size + 1, 1024 * 1024)))
            while count := src.readinto(buffer):
                block = buffer[:count]
                if copied is not None:
                    copied.update(block)
                dst.write(block)
            if copied is not None:
                expected_digest = copied.hexdigest()
        if sha256(candidate) != expected_digest or sha256(source) != expected_digest:
            raise LedgerError("读取期间模型文件发生变化，请先保存完成再重试")
        after = source.stat()
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns):
            raise LedgerConflict("读取期间模型文件发生变化，请先保存完成再重试")
        return expected_digest

    def init(self, source: Path, owner: str, message: str, *, request_id=None, working_file=None, name=None):
        source = source.resolve()
        working_file = Path(working_file).resolve() if working_file else source
        binding = {"action": "init", "source": str(source)}
        if name is not None:
            binding["name"] = name
        if working_file != source:
            binding["working_file"] = str(working_file)
        if request_id is not None:
            self._require_request(request_id)
        self.root.mkdir(parents=True, exist_ok=True)
        with self._locked(), self._staging(f"initial{source.suffix}") as (candidate,):
            self._recover_publish(required=True)
            if self.state_path.exists():
                if request_id is not None:
                    replay = self._replay(self._read(), owner, None, request_id, message, **binding)
                    if replay is not None:
                        return replay["version"]
                raise LedgerConflict("仓库已初始化")
            (self.root / "snapshots").mkdir(exist_ok=True)
            (self.root / "work").mkdir(exist_ok=True)
            digest = self._freeze(source, candidate)
            publish = self._prepare_version(candidate)
            source_stamp = self._verified_file_stamp(source, digest)
            if source_stamp is None:
                raise LedgerError("初始化候选与源文件 SHA-256 不符")
            stamp = source_stamp if working_file == source else self._verified_file_stamp(working_file, digest)
            requested = os.environ.get("MODELLEDGER_STORAGE", STORAGE_AUTO) if self.storage_mode is None else self.storage_mode
            try:
                backend, _ = resolve_storage_backend(requested, git_bin=self.git_bin)
            except StorageBackendError as exc:
                raise LedgerError(str(exc)) from exc
            created_git_store = False
            if backend == STORAGE_GIT:
                git_store = self._git_store()
                existed = git_store.git_dir.exists()
                try:
                    git_store.init_store()
                    created_git_store = not existed
                except StorageBackendError as exc:
                    if str(requested).strip().lower() == STORAGE_AUTO:
                        backend = STORAGE_LOCAL
                    else:
                        raise LedgerError(str(exc)) from exc
            state = {"head": None, "versions": {}, "checkouts": {},
                     "working_file": str(working_file), "storage_backend": backend}
            if name is not None:
                state["name"] = name
            if request_id is not None:
                state["requests"] = {request_id: binding}
            try:
                return self._stash(state, candidate, "v1", owner, message, request_id,
                                   candidate_digest=digest, prepared_cache=publish,
                                   verified_stamp=stamp, allow_unverified_stamp=False)
            except Exception:
                if created_git_store and not self.state_path.exists() and not self._pending_publish():
                    try:
                        self._git_store().cleanup_store()
                    except Exception:
                        pass
                raise

    def _record_state(self, source, owner, request_id, message, remember_source=False):
        """Preflight or recheck under the ledger lock. Never publish the preflight state."""
        self._require_request(request_id)
        state = self._read()
        if state["checkouts"]:
            raise LedgerBlocked("还有图层正在签出，请先完成或撤销当前签出，再存档")
        replay = self._replay(state, owner, None, request_id, message, action="record",
                              source=source, remember_source=remember_source)
        self._recover_publish(required=replay is None)
        if replay is None:
            self._guard_stale_disk(state, source)
        return state, replay

    @contextmanager
    def _prepare_record(self, source, head):
        """Only the private candidate and its derived files may be written here."""
        with self._staging(f"record{source.suffix}") as (candidate,):
            digest = self._freeze(source, candidate)
            if digest == head["sha256"] and head["kind"] != "checkpoint":
                raise LedgerConflict("源文件与当前最新版本完全一致，无需重复存档")
            publish = self._prepare_version(candidate)
            yield _PreparedRecord(candidate, digest, publish)

    def _publish_record(self, state, prepared, source, owner, request_id, message, remember_source=False):
        stamp = self.file_stamp(source)
        if not stamp or sha256(source) != prepared.digest or stamp != self.file_stamp(source):
            raise LedgerError("记版本期间模型文件发生变化，请重试")
        state.setdefault("requests", {})[request_id] = {
            "action": "record", "source": str(source), "remember_source": remember_source}
        if remember_source:
            state["working_file"] = str(source)
        working = state.get("working_file")
        version = self._stash(state, prepared.candidate, self._next_version(state), owner, message, request_id,
                              candidate_digest=prepared.digest, prepared_cache=prepared.publish,
                              verified_stamp=stamp if working and Path(working).resolve() == source else None)
        return {"version": version, "replayed": False}

    def record(self, source: Path, owner: str, request_id: str, message: str, *, remember_source=False,
               expected_head=None):
        source = source.resolve()
        with self._locked():
            state, replay = self._record_state(source, owner, request_id, message, remember_source)
            if replay is not None:
                return replay
            if expected_head is not None and state["head"] != expected_head:
                raise LedgerConflict("恢复点建立后最新版本已变化，保留副本，需人工核对")
            head = state["versions"][state["head"]]
            self._version_path(head)
            with self._prepare_record(source, head) as prepared:
                return self._publish_record(state, prepared, source, owner, request_id, message, remember_source)

    def status(self):
        with self._locked():
            warning = self._recover_publish(required=False)
            state = self._read()
        status = {"manual_save": state.get("manual_save", True),
                  "retention_days": state.get("retention_days", 7), "draft": state.get("draft", ""),
                  "checkpoint_bytes": sum(v.get("size", 0) for v in state["versions"].values()
                                          if v["kind"] == "checkpoint" and not v.get("expired")),
                  "head": state["head"], "working_file": state.get("working_file"),
                  "storage_backend": state.get("storage_backend", STORAGE_LOCAL),
                  "versions": [self._public(row, "snapshot") for row in state["versions"].values()],
                  "checkouts": [self._public(row, "work_copy") for row in state["checkouts"].values()]}
        if warning:
            status["recovery_warning"] = warning
        else:
            status.update(self._display_summary(state))
        if "name" in state:
            status["name"] = state["name"]
        return status

    def _collaboration_models(self):
        models = getattr(self.adapter, "collaboration_models", (COLLABORATION_PESSIMISTIC,))
        if callable(models):
            models = models()
        if isinstance(models, str):
            return (models,)
        return tuple(models or ())

    def checkout(self, owner: str, selector, *, include_structure: bool = False):
        if COLLABORATION_PESSIMISTIC not in self._collaboration_models():
            raise LedgerBlocked("宿主适配器不支持悲观签出")
        with self._locked():
            state = self._read()
            head = state["head"]
            snapshot = self._version_path(state["versions"][head])
            items = self._resolve_scope(snapshot, selector, include_structure)
            self._check_scope_locks(state, items)
            checkout_id = uuid4().hex
            path = Path("work") / f"{checkout_id}{snapshot.suffix}"
            target = self._repo_path(path, "work")
            row = {"checkout_id": checkout_id, "owner": owner, "baseline": head,
                   "work_copy": path.as_posix(), "created_at": timestamp(), **scope_fields(items)}
            with self._staging(f"checkout{snapshot.suffix}") as (candidate,):
                shutil.copyfile(snapshot, candidate)
                if sha256(candidate) != state["versions"][head]["sha256"]:
                    raise LedgerError("工作副本与基线 SHA-256 不符")
                self._version_path(state["versions"][head])
                candidate.rename(target)
                state["checkouts"][checkout_id] = row
                self._save_with_file(state, target, "checkouts", checkout_id)
            return self._public(row, "work_copy")

    def expand_checkout(self, owner: str, checkout_id: str, selectors, *, include_structure: bool = False):
        if COLLABORATION_PESSIMISTIC not in self._collaboration_models():
            raise LedgerBlocked("宿主适配器不支持悲观签出")
        with self._locked():
            state = self._read()
            checkout = self._checkout(state, owner, checkout_id)
            expected_head = state["head"]
            base_record = state["versions"][checkout["baseline"]]
            head_record = state["versions"][expected_head]

        head = self._version_path(head_record)
        items = self._resolve_scope(head, selectors, include_structure)
        new_items = [item for item in items if item["id"] not in checkout["scope"]]
        if not new_items:
            raise LedgerError("所选资源已在当前签出范围内，无需扩展")
        self._check_scope_locks(state, new_items, exclude=checkout_id)

        if checkout["baseline"] != expected_head:
            baseline = self._version_path(base_record)
            new_ids = [item["id"] for item in new_items]
            compare_scope = getattr(self.adapter, "compare_scope", None)
            if compare_scope is not None:
                comparisons = [compare_scope(baseline, baseline, head, new_ids)]
            else:
                comparisons = [self.adapter.compare(baseline, baseline, head, key) for key in new_ids]
            stale = [result for result in comparisons if not result.head_equals_base]
            if stale:
                targets = "、".join(f'{item["path"]} ({item["id"]})' for item in new_items)
                details = "；".join(dict.fromkeys(detail for result in stale for detail in result.details))
                raise LedgerConflict(f'HEAD {expected_head} 中的目标资源 {targets} 较工作副本基线 '
                                     f'{checkout["baseline"]} 已更新，禁止盲目覆盖。{details}')

        with self._locked():
            state = self._read()
            if self._checkout(state, owner, checkout_id) != checkout:
                raise LedgerConflict("签出记录已变化，请重新检查")
            if state["head"] != expected_head:
                raise LedgerConflict(f'HEAD 已推进，预期 {expected_head}，实际 {state["head"]}，请重试')
            self._check_scope_locks(state, new_items, exclude=checkout_id)
            self._version_path(base_record)
            if checkout["baseline"] != expected_head:
                self._version_path(head_record)
            checkout.update(scope_fields(checkout["scope_items"] + new_items))
            state["checkouts"][checkout_id] = checkout
            self._save(state)
            return self._public(checkout, "work_copy")

    def _checkout(self, state, owner, checkout_id):
        row = state["checkouts"].get(checkout_id)
        if row is None or row["owner"] != owner:
            raise LedgerConflict(f"{owner} 未持有签出 {checkout_id}")
        return row

    def release(self, owner: str, checkout_id: str):
        with self._locked():
            state = self._read()
            row = self._checkout(state, owner, checkout_id)
            del state["checkouts"][checkout_id]
            self._save(state)
            return self._public(row, "work_copy")

    @staticmethod
    def _require_request(request_id):
        if not isinstance(request_id, str) or not request_id.strip():
            raise LedgerError("操作必须提供 request_id")

    def _replay(self, state, owner, checkout_id, request_id, message, **binding):
        if request_id in state.get("folded_requests", {}):
            raise LedgerConflict("该保存请求已合并到图层显示历史，不能重复发布")
        if "source" in binding:
            binding["source"] = str(binding["source"])
        reused = state.get("reused", {}).get(request_id)
        if reused:
            if (checkout_id is not None or reused[:2] != [owner, message]
                    or state["requests"][request_id] != binding):
                raise LedgerConflict("request_id 已用于其他检查点")
            row = state["versions"][reused[2]]
            self._version_path(row)
            return {"version": self._public(row, "snapshot"), "replayed": True, "reused": True}
        for row in state["versions"].values():
            if row["request_id"] == request_id:
                if ((row["committer"], row["checkout_id"], row.get("original_message", row["message"])) != (owner, checkout_id, message)
                        or state.get("requests", {}).get(request_id, {}) != binding):
                    raise LedgerConflict(f"request_id 已用于其他提交 {request_id}")
                self._version_path(row)
                return {"version": self._public(row, "snapshot"), "replayed": True}
        return None

    def _prepare_candidate(self, baseline, frozen, head, head_digest, candidate, selection, *, optimistic=False):
        scope = selection["scope"]
        scope_set = set(scope)
        single = len(scope) == 1 and not selection["includes_structure"]
        impact = self.adapter.inspect(baseline, frozen)
        outside = "超出提交范围的容器" if optimistic else "未签出的容器"
        blockers = [f"{outside} {key}，{'；'.join(reasons)}"
                    for key, reasons in impact.affected.items() if key not in scope_set]
        blockers.extend(impact.blockers)
        if blockers:
            raise LedgerBlocked("签入被阻断，" + "；".join(blockers))
        if not scope_set.intersection(impact.affected):
            if optimistic:
                raise LedgerConflict("提交范围无变更")
            raise LedgerConflict("签出容器无变更" if single else "签出范围无变更")

        if single:
            comparison = self.adapter.compare(baseline, frozen, head, scope[0])
        else:
            compare_scope = getattr(self.adapter, "compare_scope", None)
            apply_scope = getattr(self.adapter, "apply_scope", None)
            if compare_scope is None or apply_scope is None:
                raise LedgerBlocked("宿主适配器不支持多资源或图层结构签入")
            comparison = compare_scope(baseline, frozen, head, scope)
        if comparison.head_equals_work:
            shutil.copyfile(head, candidate)
        elif comparison.head_equals_base:
            if single:
                self.adapter.apply(frozen, head, scope[0], candidate)
            else:
                apply_scope(frozen, head, scope, candidate)
        else:
            raise LedgerConflict(f'容器 {selection["container_path"]} ({"、".join(scope)}) 三方冲突，'
                                 + "；".join(comparison.details))

        if candidate.is_symlink() or not candidate.is_file():
            raise LedgerError("适配器未生成有效候选文件")
        candidate_digest = sha256(candidate)
        if comparison.head_equals_work and candidate_digest != head_digest:
            raise LedgerError("同结果候选与主版本 SHA-256 不符")

        check = getattr(self.adapter, "check", None)
        if callable(check):
            result = check(candidate, baseline=baseline, head=head, scope=list(scope))
            if candidate.is_symlink() or not candidate.is_file() or sha256(candidate) != candidate_digest:
                raise LedgerError("合并后检查期间候选快照发生变化，请重试")
            if not result.passed or result.blockers:
                reasons = "；".join(result.blockers + result.details) or "宿主检查未通过"
                raise LedgerBlocked(f"合并后检查被阻断，{reasons}")
        return candidate_digest

    def _recheck_inputs(self, state, expected_head, base_record, head_record, work, frozen, work_digest):
        if state["head"] != expected_head:
            raise LedgerConflict(f'HEAD 已推进，预期 {expected_head}，实际 {state["head"]}，请重试')
        self._version_path(base_record)
        self._version_path(head_record)
        try:
            unchanged = sha256(work) == sha256(frozen) == work_digest
        except FileNotFoundError as exc:
            raise LedgerError("签入期间工作副本或暂存副本缺失，请重试") from exc
        if not unchanged:
            raise LedgerError("签入期间工作副本发生变化，请重试")

    def checkin(self, owner: str, checkout_id: str, request_id: str, message: str):
        self._require_request(request_id)
        with self._locked():
            state = self._read()
            replay = self._replay(state, owner, checkout_id, request_id, message)
            self._recover_publish(required=replay is None)
            if replay is not None:
                return replay
            checkout = self._checkout(state, owner, checkout_id)
            expected_head = state["head"]
            base_record = state["versions"][checkout["baseline"]]
            head_record = state["versions"][expected_head]

        baseline, head = self._version_path(base_record), self._version_path(head_record)
        work = self._repo_path(checkout["work_copy"], "work")
        with self._staging(f"work{work.suffix}", f"candidate{head.suffix}") as (frozen, candidate):
            try:
                work_digest = self._freeze(work, frozen)
            except FileNotFoundError as exc:
                raise LedgerError(f"工作副本缺失 {work}，请恢复后重试") from exc

            candidate_digest = self._prepare_candidate(baseline, frozen, head, head_record["sha256"],
                                                       candidate, checkout)

            with self._locked():
                state = self._read()
                replay = self._replay(state, owner, checkout_id, request_id, message)
                if replay is not None:
                    return replay
                if self._checkout(state, owner, checkout_id) != checkout:
                    raise LedgerError("签出记录已变化，请重新检查")
                self._recheck_inputs(state, expected_head, base_record, head_record, work, frozen, work_digest)
                version_id = self._next_version(state)
                version = self._stash(state, candidate, version_id, owner, message, request_id, checkout_id,
                                      candidate_digest=candidate_digest)
                return {"version": version, "replayed": False}

    def commit_optimistic(self, owner: str, baseline_version: str, work: Path, scope, request_id: str,
                          message: str, *, include_structure: bool = False):
        if COLLABORATION_OPTIMISTIC not in self._collaboration_models():
            raise LedgerBlocked("宿主适配器不支持乐观提交")
        self._require_request(request_id)
        work = Path(work).resolve()
        selectors = self._scope_selectors(scope)
        if not work.is_file():
            raise LedgerError(f"工作副本缺失 {work}，请恢复后重试")
        try:
            work_digest = sha256(work)
        except FileNotFoundError as exc:
            raise LedgerError(f"工作副本缺失 {work}，请恢复后重试") from exc
        binding = {"action": "commit_optimistic", "baseline_version": baseline_version,
                   "source": str(work), "scope": selectors, "include_structure": include_structure,
                   "work_sha256": work_digest}
        with self._locked():
            state = self._read()
            replay = self._replay(state, owner, None, request_id, message, **binding)
            self._recover_publish(required=replay is None)
            if replay is not None:
                return replay
            base_record = state["versions"].get(baseline_version)
            if base_record is None:
                raise LedgerError(f"基线版本不存在 {baseline_version}")
            expected_head = state["head"]
            head_record = state["versions"][expected_head]

        baseline, head = self._version_path(base_record), self._version_path(head_record)
        items = self._resolve_scope(baseline, selectors, include_structure)
        with self._staging(f"work{work.suffix}", f"candidate{head.suffix}") as (frozen, candidate):
            try:
                self._freeze(work, frozen, work_digest)
            except FileNotFoundError as exc:
                raise LedgerError(f"工作副本缺失 {work}，请恢复后重试") from exc
            candidate_digest = self._prepare_candidate(baseline, frozen, head, head_record["sha256"],
                                                       candidate, scope_fields(items), optimistic=True)
            with self._locked():
                state = self._read()
                replay = self._replay(state, owner, None, request_id, message, **binding)
                if replay is not None:
                    return replay
                self._recheck_inputs(state, expected_head, base_record, head_record, work, frozen, work_digest)
                self._check_scope_locks(state, items)
                state.setdefault("requests", {})[request_id] = binding
                version_id = self._next_version(state)
                version = self._stash(state, candidate, version_id, owner, message, request_id,
                                      candidate_digest=candidate_digest)
                return {"version": version, "replayed": False}
