"""Delete saved versions from a model repository. Offline, preview by default."""
import argparse
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import shutil

if __package__:
    from .history_migration import build_area, fingerprint, size, swap
    from .ledger_core import Ledger, LedgerError
    from .storage_backend import GitSnapshotStore
    from .workspace_store import WorkspaceStore
else:
    from history_migration import build_area, fingerprint, size, swap
    from ledger_core import Ledger, LedgerError
    from storage_backend import GitSnapshotStore
    from workspace_store import WorkspaceStore

VERSION_REF = "refs/modelledger/versions/"


@contextmanager
def references(root, ledger):
    """Hold the project lock and yield versions that other records still need."""
    internal = root.parent.parent
    if root.parent.name != "models" or internal.name != ".modelledger":
        yield set()
        return
    store = WorkspaceStore(internal.parent)
    with store._locked() as project:
        yield store._history_references(project, ledger)


def drop_rows(state, selected):
    """Detach the versions in place. Returns the removed rows."""
    rows = state["versions"]
    removed = {key: rows[key] for key in rows if key in selected}
    for row in rows.values():
        while row["parent_id"] in removed:
            row["parent_id"] = removed[row["parent_id"]]["parent_id"]
            row.pop("display_parent", None)
    # None keeps the number reserved without claiming the content equals another version.
    state.setdefault("tombstones", {}).update(dict.fromkeys(removed))
    state.setdefault("folded_requests", {}).update(
        {row["request_id"]: key for key, row in removed.items() if row.get("request_id")})
    for key in removed:
        del rows[key]
    return removed


def rewrite_git(ledger, stage, state, removed):
    """Rebuild commits without the removed versions, reusing the stored blobs."""
    shutil.copytree(ledger._repo_path("gitstore.git"), stage / "gitstore.git")
    store = GitSnapshotStore(stage)
    dropped = {row["git_commit"] for row in removed.values()}
    mapping, refs = {}, []

    def parents(oid):
        raw = store._run(["cat-file", "commit", oid]).stdout
        return raw, [line[7:].decode() for line in raw.split(b"\n\n", 1)[0].split(b"\n") if line.startswith(b"parent ")]

    def survivor(oid):
        while oid in dropped:
            above = parents(oid)[1]
            if len(above) != 1:
                raise LedgerError("被删版本的提交没有唯一的父提交")
            oid = above[0]
        return mapping.get(oid, oid)

    main = store._run(["rev-parse", "refs/heads/main"]).stdout.decode().strip()
    for key, row in state["versions"].items():
        if row["kind"] != "version":
            continue
        old = row["git_commit"]
        raw, above = parents(old)
        head, body = raw.split(b"\n\n", 1)
        for oid in above:
            head = head.replace(b"parent " + oid.encode(), b"parent " + survivor(oid).encode())
        new = store._run(["hash-object", "-t", "commit", "-w", "--stdin"], data=head + b"\n\n" + body).stdout.decode().strip()
        mapping[old] = row["git_commit"] = new
        refs.append(f"update {VERSION_REF}{key} {new} {old}")
    refs += [f'delete {VERSION_REF}{key} {row["git_commit"]}' for key, row in removed.items()]
    refs.append(f"update refs/heads/main {survivor(main)} {main}")
    store._run(["update-ref", "--no-deref", "--stdin"], data=("\n".join(["start", *refs, "commit"]) + "\n").encode())
    store._run(["-c", "pack.threads=2", "gc", "--prune=now"], timeout=900)

    kept = {row["git_blob"] for row in state["versions"].values() if row.get("git_blob")}
    for row in state["versions"].values():
        if row["kind"] == "version":
            suffix = Path(row["snapshot"]).suffix
            blob = store._run(["rev-parse", f'{row["git_commit"]}:model{suffix}']).stdout.decode().strip()
            if blob != row["git_blob"]:
                raise LedgerError("提交指向错误的快照")
            store.restore_blob(blob, stage / "probe", row["sha256"])
    for row in removed.values():
        if row["git_blob"] not in kept and store._run(["cat-file", "-e", row["git_blob"]], check=False).returncode == 0:
            raise LedgerError("被删快照仍留在 Git 中")


def leftovers(ledger, state, removed):
    """Files owned only by the removed versions."""
    used = {row["snapshot"] for row in state["versions"].values()}
    files = [ledger._repo_path(row["snapshot"], "snapshots") for row in removed.values() if row["snapshot"] not in used]
    for key in removed:
        files += [ledger._repo_path(f"meta/{key}.json", "meta"), ledger._repo_path(f"meta/{key}.index.json", "meta"),
                  ledger._repo_path(f"previews/{key}.png", "previews"), ledger._repo_path(f"previews/{key}.svg", "previews")]
    return [path for path in files if path.is_file()]


def delete(repo, versions, *, confirm=None):
    root = Path(repo).resolve()
    ledger = Ledger(root, None)
    selected = set(versions)
    with references(root, ledger) as needed, ledger._locked():
        ledger._recover_publish(required=True)
        state = ledger._read()
        rows = state["versions"]
        if not selected or selected - rows.keys():
            raise LedgerError("名单为空或含未知版本")
        if any(rows[key]["kind"] != "version" or not rows[key]["parent_id"] for key in selected):
            raise LedgerError("只能删除已保存版本，且不能删除根节点")
        if state["checkouts"]:
            raise LedgerError("请先结束所有签出")
        blocked = selected & (set(needed) | {state["head"]})
        if blocked:
            raise LedgerError("仍被当前位置、议题、阶段归档或待处理恢复使用：" + "、".join(sorted(blocked)))
        token = fingerprint([str(root), "delete", state, sorted(selected)])
        names = {key: rows[key]["message"] for key in rows if key in selected}
        git = state.get("storage_backend") == "git"
        removed = drop_rows(state, selected)
        files = leftovers(ledger, state, removed)
        report = dict(delete=names, moved={k: r["parent_id"] for k, r in rows.items()
                                           if r["parent_id"] != ledger._read()["versions"][k]["parent_id"]},
                      files=len(files), bytes=sum(path.stat().st_size for path in files))
        if not confirm:
            return dict(report, confirm=token)
        if confirm != token:
            raise LedgerError("确认码无效或仓库已改变，请重新预览")
        with build_area(root) as stage, ExitStack() as undo:
            if git:
                rewrite_git(ledger, stage, state, removed)
                store = ledger._repo_path("gitstore.git")
                before = size(store)
                swap(store, stage / "old.git", stage / store.name, undo)
                report.update(git_before=before, git_after=size(store))
            ledger._save(state)
            undo.pop_all()
        # The new history is durable. A failure below only leaves unused files.
        left = []
        for path in files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                left.append(path.name)
        return dict(report, applied=True, not_removed=left)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo")
    parser.add_argument("versions", help="逗号分隔，例如 v2,v3")
    parser.add_argument("--confirm")
    args = parser.parse_args()
    print(json.dumps(delete(args.repo, args.versions.split(","), confirm=args.confirm), ensure_ascii=False, indent=2))
