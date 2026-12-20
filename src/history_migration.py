"""Offline migration of legacy, linear model repositories. Preview by default."""
import argparse
from contextlib import ExitStack, nullcontext, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256 as hash_bytes
import json
from pathlib import Path
import re
from uuid import uuid4

if __package__:
    from .ledger_core import Ledger, LedgerError, sha256, timestamp
    from .storage_backend import GitSnapshotStore, remove_tree
    from .workspace_common import read_json, write_json, file_lock
else:
    from ledger_core import Ledger, LedgerError, sha256, timestamp
    from storage_backend import GitSnapshotStore, remove_tree
    from workspace_common import read_json, write_json, file_lock


def fingerprint(value):
    return hash_bytes(json.dumps(value, sort_keys=True).encode()).hexdigest()


def size(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


@contextmanager
def build_area(root):
    # Git objects may be read-only on Windows, even on failed builds.
    stage = root / f"rebuild-{uuid4().hex}"
    stage.mkdir()
    try:
        yield stage
    finally:
        remove_tree(stage)


def checked(folder, name):
    path = folder / name
    if not re.fullmatch(r"[0-9a-f]{32}\.(json|3dm)", name) or path.resolve() != path:
        raise LedgerError("恢复文件路径无效")
    return path


def groups_for(folder, model):
    groups = {}
    for path in sorted(folder.glob("*.json")):
        if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
            continue
        group = read_json(checked(folder, path.name))
        if group.get("model") != model:
            continue
        if group["status"] not in ("recorded", "unchanged", "boundary"):
            raise LedgerError(f"请先处理恢复组 {path.stem}")
        groups[path.name] = group
    return groups


def convert_groups(folder, groups, rows, now):
    ids = {r["sha256"]: key for key, r in rows.items()}
    mapping, copies, counters = {}, {}, {}
    for key in rows:
        if "." in key:
            base, number = key.split(".")
            counters[base] = max(counters.get(base, 0), int(number))

    def convert(name, expected=None):
        if name in mapping:
            key = mapping[name]
            if expected and rows[key]["sha256"] != expected:
                raise LedgerError("同一恢复文件的校验记录不一致")
            return key
        path = checked(folder, name)
        digest = sha256(path)
        if expected and digest != expected:
            raise LedgerError(f"恢复文件校验失败 {name}")
        if digest not in ids:
            parent = group["head"]
            base = parent
            while rows[base]["kind"] == "checkpoint":
                base = rows[base]["parent_id"]
            counters[base] = counters.get(base, 0) + 1
            key = f"{base}.{counters[base]}"
            if key in rows:
                raise LedgerError("恢复点编号冲突")
            rows[key] = dict(version_id=key, parent_id=parent, kind="checkpoint", source="migrated",
                             sha256=digest, snapshot=f"snapshots/{key}-{name}", session=group.get("session"),
                             pinned=False, absorbed_by=None, absorbed_at=None, request_id=None, checkout_id=None,
                             size=path.stat().st_size, message="迁移恢复副本", committer=group["owner"], created_at=now)
            copies[name] = ids[digest] = key
        mapping[name] = ids[digest]
        return mapping[name]

    for group in groups.values():
        for obj in [group, *group.get("edits", [])]:
            for field in ("before", "after"):
                item = obj.get(field)
                if isinstance(item, dict) and item.get("file"):
                    item["checkpoint"] = convert(item.pop("file"), item.get("sha256"))
                elif isinstance(item, str) and item.endswith(".3dm"):
                    obj[field] = convert(item)
    return mapping, copies


def rebuild(ledger, stage, rows):
    store = GitSnapshotStore(stage)
    store.init_store()
    parent = None
    for key, row in rows.items():
        if row["kind"] != "version":
            continue
        staged = store.stage_commit(ledger._version_path(row), version_id=key, owner=row["committer"],
                                    message=row["message"], timestamp_iso=row["created_at"], parent_commit=parent)
        parent = staged.commit_oid
        row.update(git_commit=parent, git_blob=staged.blob_oid)
    store._run(["-c", "pack.threads=2", "gc", "--prune=now"])
    for row in rows.values():
        if row["kind"] == "version":
            suffix = Path(row["snapshot"]).suffix
            blob = store._run(["rev-parse", f'{row["git_commit"]}:model{suffix}']).stdout.decode().strip()
            if blob != row["git_blob"]:
                raise LedgerError("提交指向错误的快照")
            store.restore_blob(blob, stage / "probe", row["sha256"])


def change_groups(recovery, old, new, undo):
    for name, data in new.items():
        path = checked(recovery, name)
        if read_json(path) != old[name]:
            raise LedgerError("恢复组已变化")
        undo.callback(write_json, path, old[name])
        write_json(path, data)


def swap(current, saved, replacement, undo):
    current.rename(saved)
    undo.callback(saved.rename, current)
    replacement.rename(current)
    undo.callback(current.rename, replacement)


def execute(ledger, recovery, backup, state, groups, mapping, copies, now):
    rows = state["versions"]
    original = read_json(ledger.state_path)
    previous = {name: read_json(checked(recovery, name)) for name in groups}
    git = ledger._repo_path("gitstore.git")
    with build_area(ledger.root) as stage, ExitStack() as undo:
        if state.get("storage_backend") == "git":
            rebuild(ledger, stage, rows)
        for name, key in copies.items():
            target = ledger._repo_path(rows[key]["snapshot"], "snapshots")
            if target.exists():
                raise LedgerError("恢复副本目标已存在")
            undo.callback(target.unlink, missing_ok=True)
            if ledger._freeze(checked(recovery, name), target) != rows[key]["sha256"]:
                raise LedgerError("恢复文件已改变")
        for row in rows.values():
            if sha256(ledger._repo_path(row["snapshot"], "snapshots")) != row["sha256"]:
                raise LedgerError("迁移快照复核失败")
        backup.mkdir()
        undo.callback(backup.rmdir)
        manifest = backup / "manifest.json"
        write_json(manifest, dict(state=original, groups=previous, mapping=mapping, created_at=now,
                                  migrated=fingerprint(state), converted=fingerprint(groups)))
        undo.callback(manifest.unlink)
        if state.get("storage_backend") == "git":
            swap(git, backup / git.name, stage / git.name, undo)
        change_groups(recovery, previous, groups, undo)
        ledger._save(state)
        undo.pop_all()


def maintenance(ledger, recovery, backup, state, action, confirm):
    manifest = read_json(backup / "manifest.json")
    originals = manifest["groups"]
    groups = {name: read_json(checked(recovery, name)) for name in originals}
    if fingerprint(groups) != manifest["converted"]:
        raise LedgerError("恢复组已变化，需人工核对")
    token = fingerprint([str(ledger.root), action, manifest, state])
    deadline = datetime.fromisoformat(manifest["created_at"]) + timedelta(days=7)
    if not confirm:
        return dict(confirm=token, action=action, deadline=deadline.isoformat(), bytes=size(backup))
    if token != confirm:
        raise LedgerError("确认码无效")
    if action == "rollback":
        if fingerprint(state) != manifest["migrated"]:
            raise LedgerError("迁移后仓库已改变，禁止覆盖")
        for name, key in manifest["mapping"].items():
            if sha256(checked(recovery, name)) != state["versions"][key]["sha256"]:
                raise LedgerError("旧恢复副本已变化")
        with ExitStack() as undo:
            if state.get("storage_backend") == "git":
                git = ledger._repo_path("gitstore.git")
                swap(git, backup / "rebuilt.git", backup / git.name, undo)
            change_groups(recovery, groups, originals, undo)
            for key in state["versions"].keys() - manifest["state"]["versions"].keys():
                src = ledger._repo_path(state["versions"][key]["snapshot"], "snapshots")
                saved = backup / src.name
                src.rename(saved)
                undo.callback(saved.rename, src)
            archive = ledger.root / f"rolled-back-{uuid4().hex}"
            backup.rename(archive)
            undo.callback(archive.rename, backup)
            write_json(ledger.state_path, manifest["state"])
            undo.pop_all()
        return dict(rolled_back=True, archive=str(archive))
    if datetime.fromisoformat(timestamp()) < deadline:
        raise LedgerError("备份未满 7 天")
    files = []
    for name, key in manifest["mapping"].items():
        path = checked(recovery, name)
        if path.exists():
            row = state["versions"][key]
            if sha256(path) != row["sha256"]:
                raise LedgerError("恢复副本校验失败")
            if not (row.get("kind") == "checkpoint" and row.get("expired") and row.get("expired_at")):
                ledger._version_path(row)
            files.append(path)
    for path in files:
        path.unlink()
    remove_tree(backup)
    return dict(purged=True, files=len(files))


def migrate(repo, demote=(), *, confirm=None, action="migrate"):
    root = Path(repo).resolve()
    ledger = Ledger(root, None)
    backup = ledger._repo_path("legacy-backup")
    internal = root.parent.parent if root.parent.name == "models" and root.parent.parent.name == ".modelledger" else None
    recovery = (internal or root) / "recovery"
    if recovery.resolve() != recovery or action not in ("migrate", "rollback", "purge"):
        raise LedgerError("路径或动作无效")
    lock = file_lock(internal / "project.lock") if internal else nullcontext()
    with lock, ledger._locked():
        ledger._recover_publish(required=True)
        state = read_json(ledger.state_path)
        if state["checkouts"]:
            raise LedgerError("请先结束所有签出")
        if action != "migrate":
            return maintenance(ledger, recovery, backup, state, action, confirm)
        if backup.exists() or state.get("history_migrated"):
            raise LedgerError("已迁移或存在旧备份")
        rows = state["versions"]
        selected = set(demote)
        if selected.difference(rows) or "v1" in selected or any("." in key for key in selected):
            raise LedgerError("降级名单含未知节点或根节点")
        groups = groups_for(recovery, root.name)
        before = fingerprint([state, groups])
        candidates = []
        last = None
        trailing = False
        preserved = set()
        for key, row in rows.items():
            is_checkpoint = row.get("kind") == "checkpoint"
            pattern = r"v[1-9]\d*\.[1-9]\d*" if is_checkpoint else r"v[1-9]\d*"
            if (row["parent_id"] != last or (trailing and not is_checkpoint) or row.get("expired")
                    or not re.fullmatch(pattern, key) or key != row["version_id"]):
                raise LedgerError("仅支持旧线性仓库")
            if is_checkpoint:
                trailing = True
                preserved.add(key)
            elif last and re.search(r"Rhino MCP|backup:|改造前|备份", f'{row["message"]} {row.get("request_id")}', re.I):
                candidates.append(key)
            last = key
        if state["head"] != last:
            raise LedgerError("请先检查仓库当前位置")
        now = timestamp()
        following = None
        for key, row in reversed(rows.items()):
            if key in preserved:
                continue
            if key in selected:
                row.update(kind="checkpoint", source="migrated", session=None, pinned=False,
                           size=ledger._repo_path(row["snapshot"], "snapshots").stat().st_size,
                           absorbed_by=following, absorbed_at=now if following else None)
                row.pop("git_commit", None)
                row.pop("git_blob", None)
            else:
                row["kind"] = "version"
                following = key
        count = len(rows) - len(preserved)
        mapping, copies = convert_groups(recovery, groups, rows, now)
        token = fingerprint([str(root), before, sorted(selected), mapping, [r["sha256"] for r in rows.values()]])
        report = dict(candidates=candidates, demoted=sorted(selected, key=lambda k:int(k[1:])),
                      old_versions=count, versions=count-len(selected), checkpoints=len(selected)+len(copies)+len(preserved),
                      recovery=mapping, imported=copies, duplicates=len(mapping)-len(copies),
                      old_bytes=size(root), old_recovery_bytes=size(recovery))
        if not confirm:
            return dict(report, confirm=token)
        if confirm != token:
            raise LedgerError("确认码无效或仓库已改变，请重新预览")
        state.update(schema=2, history_migrated=now)
        execute(ledger, recovery, backup, state, groups, mapping, copies, now)
        return dict(report, new_bytes=size(root), backup_bytes=size(backup),
                    new_recovery_bytes=size(recovery), applied=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo")
    parser.add_argument("--demote", default="")
    parser.add_argument("--confirm")
    actions = parser.add_mutually_exclusive_group()
    for name in ("rollback", "purge"):
        actions.add_argument("--" + name, action="store_const", dest="action", const=name)
    args = parser.parse_args()
    result = migrate(args.repo, args.demote.split(",") if args.demote else (),
                     confirm=args.confirm, action=args.action or "migrate")
    print(json.dumps(result, ensure_ascii=False, indent=2))
