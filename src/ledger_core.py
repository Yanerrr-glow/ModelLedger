"""Local repository transactions over a host-supplied native model adapter."""

from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Literal, Protocol
from uuid import uuid4

if os.name == "nt":
    import msvcrt
else:
    import fcntl

if __package__:
    from .storage_backend import (
        GitSnapshotStore, STORAGE_AUTO, STORAGE_GIT, STORAGE_LOCAL,
        StorageBackendError, git_available, resolve_storage_backend,
    )
else:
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
                yield
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _read(self):
        state = json.loads(self._repo_path("state.json").read_text(encoding="utf-8"))
        for row in state["checkouts"].values():
            if "scope" not in row:
                path = row["container_path"]
                row.update(scope_fields([{"id": row["container_id"], "name": path.rsplit("::", 1)[-1],
                                          "path": path, "kind": "container"}]))
        return state

    @contextmanager
    def _staging(self, *names):
        # Inherit the repository ACL so a separate host process can use the files.
        folder = self.root / f"stage-{uuid4().hex}"
        folder.mkdir()
        paths = tuple(folder / name for name in names)
        try:
            yield paths
        finally:
            shutil.rmtree(folder)

    def _save(self, state):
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
        available = self.adapter.containers(snapshot)
        ids = [row.container_id for row in available]
        if any(not key.strip() for key in ids) or len(set(ids)) != len(ids):
            raise LedgerError("宿主返回空或重复的容器 ID")
        return available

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

    def _stash(self, state, candidate, version_id, owner, message, request_id=None, checkout_id=None):
        path = Path("snapshots") / f"{version_id}-{uuid4().hex}{candidate.suffix}"
        record = {"version_id": version_id, "parent_id": state["head"], "snapshot": path.as_posix(),
                  "sha256": sha256(candidate), "committer": owner, "message": message,
                  "request_id": request_id, "checkout_id": checkout_id, "created_at": timestamp()}
        target = self._repo_path(path, "snapshots")
        backend = state.get("storage_backend", STORAGE_LOCAL)
        cache = self.version_cache(self.root, candidate, record) if self.version_cache else nullcontext()
        with cache:
            if sha256(candidate) != record["sha256"]:
                raise LedgerError("发布前候选快照内容发生变化，请重试")
            with candidate.open("rb+") as stream:
                os.fsync(stream.fileno())
            staged = None
            if backend == STORAGE_GIT:
                parent_commit = state["versions"][state["head"]].get("git_commit") if state["head"] else None
                try:
                    staged = self._git_store().stage_commit(
                        candidate,
                        version_id=version_id,
                        owner=owner,
                        message=message,
                        timestamp_iso=record["created_at"],
                        parent_commit=parent_commit,
                    )
                except StorageBackendError as exc:
                    raise LedgerError(str(exc)) from exc
                record["git_commit"] = staged.commit_oid
                record["git_blob"] = staged.blob_oid
            try:
                candidate.rename(target)
            except Exception:
                if staged is not None:
                    self._git_store().rollback(staged)
                raise
            state["head"] = version_id
            state["versions"][version_id] = record
            if checkout_id is not None:
                del state["checkouts"][checkout_id]
            rollback_git = (lambda: self._git_store().rollback(staged)) if staged is not None else None
            self._save_with_file(state, target, "versions", version_id, on_rollback=rollback_git)
        return self._public(record, "snapshot")

    @staticmethod
    def _freeze(source, candidate):
        digest = sha256(source)
        shutil.copyfile(source, candidate)
        if sha256(candidate) != digest or sha256(source) != digest:
            raise LedgerError("读取期间模型文件发生变化，请先保存完成再重试")
        return digest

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
            if self.state_path.exists():
                if request_id is not None:
                    replay = self._replay(self._read(), owner, None, request_id, message, **binding)
                    if replay is not None:
                        return replay["version"]
                raise LedgerConflict("仓库已初始化")
            (self.root / "snapshots").mkdir(exist_ok=True)
            (self.root / "work").mkdir(exist_ok=True)
            digest = self._freeze(source, candidate)
            self._containers(candidate)
            if sha256(candidate) != digest or sha256(source) != digest:
                raise LedgerError("初始化候选与源文件 SHA-256 不符")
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
                return self._stash(state, candidate, "v1", owner, message, request_id)
            except Exception:
                if created_git_store and not self.state_path.exists():
                    try:
                        self._git_store().cleanup_store()
                    except Exception:
                        pass
                raise

    def record(self, source: Path, owner: str, request_id: str, message: str, *, remember_source=False):
        self._require_request(request_id)
        source = source.resolve()
        with self._locked():
            state = self._read()
            if state["checkouts"]:
                raise LedgerBlocked("还有图层正在签出，请先完成或撤销当前签出，再存档")
            replay = self._replay(state, owner, None, request_id, message, action="record",
                                  source=source, remember_source=remember_source)
            if replay is not None:
                return replay
            head = state["versions"][state["head"]]
            self._version_path(head)
            with self._staging(f"record{source.suffix}") as (candidate,):
                digest = self._freeze(source, candidate)
                if digest == head["sha256"]:
                    raise LedgerConflict("源文件与当前最新版本完全一致，无需重复存档")
                self._containers(candidate)
                if sha256(candidate) != digest or sha256(source) != digest:
                    raise LedgerError("记版本期间模型文件发生变化，请重试")
                state.setdefault("requests", {})[request_id] = {
                    "action": "record", "source": str(source), "remember_source": remember_source}
                if remember_source:
                    state["working_file"] = str(source)
                version_id = f'v{len(state["versions"]) + 1}'
                version = self._stash(state, candidate, version_id, owner, message, request_id)
                return {"version": version, "replayed": False}

    def status(self):
        with self._locked():
            state = self._read()
        status = {"head": state["head"], "working_file": state.get("working_file"),
                  "storage_backend": state.get("storage_backend", STORAGE_LOCAL),
                  "versions": [self._public(row, "snapshot") for row in state["versions"].values()],
                  "checkouts": [self._public(row, "work_copy") for row in state["checkouts"].values()]}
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
        if "source" in binding:
            binding["source"] = str(binding["source"])
        for row in state["versions"].values():
            if row["request_id"] == request_id:
                if ((row["committer"], row["checkout_id"], row["message"]) != (owner, checkout_id, message)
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
                work_digest = sha256(work)
                shutil.copyfile(work, frozen)
                unchanged = sha256(work) == sha256(frozen) == work_digest
            except FileNotFoundError as exc:
                raise LedgerError(f"工作副本缺失 {work}，请恢复后重试") from exc
            if not unchanged:
                raise LedgerError("读取期间工作副本发生变化，请重试")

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
                version_id = f'v{len(state["versions"]) + 1}'
                if candidate.is_symlink() or not candidate.is_file() or sha256(candidate) != candidate_digest:
                    raise LedgerError("发布前候选快照发生变化，请重试")
                version = self._stash(state, candidate, version_id, owner, message, request_id, checkout_id)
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
                frozen_digest = self._freeze(work, frozen)
            except FileNotFoundError as exc:
                raise LedgerError(f"工作副本缺失 {work}，请恢复后重试") from exc
            if frozen_digest != work_digest:
                raise LedgerError("读取期间工作副本发生变化，请重试")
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
                version_id = f'v{len(state["versions"]) + 1}'
                if candidate.is_symlink() or not candidate.is_file() or sha256(candidate) != candidate_digest:
                    raise LedgerError("发布前候选快照发生变化，请重试")
                version = self._stash(state, candidate, version_id, owner, message, request_id)
                return {"version": version, "replayed": False}
