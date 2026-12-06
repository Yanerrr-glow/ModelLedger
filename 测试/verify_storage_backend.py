"""Verify Git-preferred snapshot storage backend and automatic local fallback."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from test_temp import managed_temp_dir

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import ledger_core
from ledger_core import Ledger, LedgerError, sha256
from storage_backend import (
    GitSnapshotStore, STORAGE_AUTO, STORAGE_GIT, STORAGE_LOCAL,
    StorageBackendError, _clean_git_env, git_available, resolve_storage_backend,
)
from contract_suite import MappingAdapter, mapping_scenario, repository_files


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def run_git(git_dir: Path, *args: str) -> str:
    exe = git_available()
    require(exe is not None, "测试环境需要安装 git 才能验证 git 存储后端")
    proc = subprocess.run(
        [exe, "--git-dir", str(git_dir), *args],
        env=_clean_git_env(), capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def verify(*, keep=False):
    adapter = MappingAdapter()

    with managed_temp_dir("verify-storage-backend", keep=keep) as root:
        # 1. Auto prefers Git when available; real bare repo commits & refs exist.
        case1 = root / "auto-git"
        case1.mkdir()
        scenario = mapping_scenario(case1)
        ledger = Ledger(case1 / "repo", adapter)
        v1 = ledger.init(scenario.source, "Alice", "首版入库")
        require(ledger.status()["storage_backend"] == STORAGE_GIT, "有 git 时 auto 应优先选择 git")
        require(v1.get("git_commit") and v1.get("git_blob"), "git 后端未记录 commit/blob")
        git_dir = ledger.root / "gitstore.git"
        require(git_dir.is_dir(), "未创建裸仓 gitstore.git")
        store = GitSnapshotStore(ledger.root)
        require(store.verify_objects(v1["git_commit"], v1["git_blob"]), "gitstore.git 缺少 v1 对象")

        co = ledger.checkout("Alice", scenario.target.container_id)
        scenario.edit_target(Path(co["work_copy"]))
        v2 = ledger.checkin("Alice", co["checkout_id"], "req-v2", "修改入口")["version"]
        require(v2.get("git_commit") and v2.get("git_blob"), "v2 缺少 git 元数据")
        log_lines = run_git(git_dir, "log", "--format=%H %s", "refs/heads/main").splitlines()
        require(len(log_lines) == 2 and log_lines[0].startswith(v2["git_commit"])
                and log_lines[1].startswith(v1["git_commit"]), f"git 历史链异常：{log_lines}")
        require(run_git(git_dir, "rev-parse", "refs/modelledger/versions/v1") == v1["git_commit"], "v1 ref 不符")
        require(run_git(git_dir, "rev-parse", "refs/modelledger/versions/v2") == v2["git_commit"], "v2 ref 不符")
        print("[PASS] 01 auto 优先选择 git 裸仓并写入完整 commit 链与版本 ref")

        # 2. Materialized snapshot recovery from gitstore.git + fail-closed tampering detection.
        v1_path = Path(v1["snapshot"])
        v1_bytes = v1_path.read_bytes()
        v1_path.unlink()
        require(not v1_path.exists(), "删除缓存快照失败")
        restored = ledger._version_path(ledger._read()["versions"]["v1"])
        require(restored == v1_path and restored.read_bytes() == v1_bytes
                and sha256(restored) == v1["sha256"], "缺失快照未能从 gitstore.git 精确恢复")
        v1_path.write_bytes(v1_bytes + b"tampered")
        try:
            ledger._version_path(ledger._read()["versions"]["v1"])
        except LedgerError as exc:
            require("SHA-256" in str(exc), f"篡改报错不符：{exc}")
        else:
            raise AssertionError("被篡改的快照文件未被拦截")
        v1_path.write_bytes(v1_bytes)
        print("[PASS] 02 git 后端支持缺失快照透明恢复且对篡改严格阻断")

        # 3. Publication failure rollback leaves gitstore.git bit-for-bit unchanged.
        co2 = ledger.checkout("Bob", scenario.other.container_id)
        scenario.edit_other(Path(co2["work_copy"]))
        before_files = repository_files(ledger.root)
        real_replace = ledger_core.os.replace

        def fail_state_replace(src, dst):
            if dst == ledger.state_path:
                raise OSError("模拟 state.json 原子替换失败")
            return real_replace(src, dst)

        with patch.object(ledger_core.os, "replace", side_effect=fail_state_replace):
            try:
                ledger.checkin("Bob", co2["checkout_id"], "req-v3", "应回滚")
            except OSError:
                pass
            else:
                raise AssertionError("预期抛出模拟 OSError")
        require(repository_files(ledger.root) == before_files, "发布失败后 gitstore.git 未逐字节回滚")
        v3 = ledger.checkin("Bob", co2["checkout_id"], "req-v3", "重试成功")["version"]
        require(v3["version_id"] == "v3" and store.verify_objects(v3["git_commit"], v3["git_blob"]),
                "回滚后重试提交未成功落入 gitstore.git")
        print("[PASS] 03 发布失败精确回滚 gitstore.git 且重试成功")

        # 4. Auto falls back to local when git is unavailable; explicit git raises error.
        case2 = root / "fallback-local"
        case2.mkdir()
        s2 = mapping_scenario(case2)
        missing_git = str(case2 / "no-such-git-executable.exe")
        require(resolve_storage_backend(STORAGE_AUTO, git_bin=missing_git) == (STORAGE_LOCAL, None),
                "无 git 时 auto 未回退 local")
        try:
            resolve_storage_backend(STORAGE_GIT, git_bin=missing_git)
        except StorageBackendError:
            pass
        else:
            raise AssertionError("显式要求 git 且无 git 时应报错")
        fallback_ledger = Ledger(case2 / "repo", adapter, git_bin=missing_git)
        fv1 = fallback_ledger.init(s2.source, "Alice", "回退本地")
        require(fallback_ledger.status()["storage_backend"] == STORAGE_LOCAL, "未回退到 local 后端")
        require("git_commit" not in fv1 and not (fallback_ledger.root / "gitstore.git").exists(),
                "local 回退不应生成 gitstore.git")
        fco = fallback_ledger.checkout("Alice", s2.target.container_id)
        s2.edit_target(Path(fco["work_copy"]))
        fv2 = fallback_ledger.checkin("Alice", fco["checkout_id"], "fb-v2", "本地提交")["version"]
        require(fv2["version_id"] == "v2" and "git_commit" not in fv2, "local 后端提交异常")
        print("[PASS] 04 无 git 环境自动静默回退 local，显式 git 模式明确报错")

        # 5. Explicit local mode stays local even when git is installed; legacy state.json compatible.
        case3 = root / "explicit-local"
        case3.mkdir()
        s3 = mapping_scenario(case3)
        local_ledger = Ledger(case3 / "repo", adapter, storage=STORAGE_LOCAL)
        local_ledger.init(s3.source, "Alice", "显式本地")
        require(local_ledger.status()["storage_backend"] == STORAGE_LOCAL
                and not (local_ledger.root / "gitstore.git").exists(), "显式 local 仍创建了 git 仓")
        raw_state = json.loads(local_ledger.state_path.read_text(encoding="utf-8"))
        del raw_state["storage_backend"]
        local_ledger.state_path.write_text(json.dumps(raw_state, ensure_ascii=False, indent=2), encoding="utf-8")
        reopened = Ledger(case3 / "repo", adapter)
        require(reopened.status()["storage_backend"] == STORAGE_LOCAL, "旧版无 storage_backend 仓库未兼容识别为 local")
        lco = reopened.checkout("Alice", s3.target.container_id)
        s3.edit_target(Path(lco["work_copy"]))
        lv2 = reopened.checkin("Alice", lco["checkout_id"], "legacy-v2", "旧仓继续提交")["version"]
        require(lv2["version_id"] == "v2" and not (reopened.root / "gitstore.git").exists(),
                "旧版 local 仓库继续提交被意外改动后端")
        print("[PASS] 05 显式 local 与历史旧版 state.json 兼容保持 local")

        # 6. Auto fallback if git init_store itself fails unexpectedly.
        case4 = root / "init-fallback"
        case4.mkdir()
        s4 = mapping_scenario(case4)
        with patch.object(GitSnapshotStore, "init_store", side_effect=StorageBackendError("模拟 git init 失败")):
            resilient = Ledger(case4 / "repo", adapter)
            resilient.init(s4.source, "Alice", "初始化异常回退")
        require(resilient.status()["storage_backend"] == STORAGE_LOCAL
                and not (resilient.root / "gitstore.git").exists(), "auto 模式下 git init 失败未回退 local")
        print("[PASS] 06 auto 模式下 git 初始化失败亦能安全回退 local")

        # 7. Isolated from poisoned GIT_* env vars & rejects invalid version_id / OID.
        case5 = root / "env-isolation"
        case5.mkdir()
        s5 = mapping_scenario(case5)
        with patch.dict("os.environ", {"GIT_DEFAULT_HASH": "sha256", "GIT_DIR": str(case5 / "bogus.git")}):
            iso_ledger = Ledger(case5 / "repo", adapter)
            iv1 = iso_ledger.init(s5.source, "Alice", "隔离污染环境变量")
        require(iso_ledger.status()["storage_backend"] == STORAGE_GIT and iv1.get("git_commit"),
                "受污染 GIT_* 环境下未能正常初始化 SHA-1 git 裸仓")
        iso_store = GitSnapshotStore(iso_ledger.root)
        for bad_ver in ("../v1", "v1.lock", "bad/name"):
            try:
                iso_store.stage_commit(
                    Path(iv1["snapshot"]), version_id=bad_ver, owner="Alice",
                    message="bad", timestamp_iso=iv1["created_at"], parent_commit=iv1["git_commit"],
                )
            except StorageBackendError:
                pass
            else:
                raise AssertionError(f"非法 version_id 未被拦截：{bad_ver}")
        try:
            iso_store.restore_blob("HEAD^{blob}", case5 / "out.json", iv1["sha256"])
        except StorageBackendError:
            pass
        else:
            raise AssertionError("非 40 位十六进制 OID 未被拦截")
        print("[PASS] 07 免疫受污染 GIT_* 环境变量并前置拦截非法版本名与 OID")

        # 8. Atomic CAS transaction & rollback refuses to clobber advanced main or existing refs.
        before_iso = repository_files(iso_ledger.root)
        try:
            iso_store.stage_commit(
                Path(iv1["snapshot"]), version_id="v1", owner="Alice",
                message="重复版本名应原子失败", timestamp_iso=iv1["created_at"], parent_commit=iv1["git_commit"],
            )
        except StorageBackendError:
            pass
        else:
            raise AssertionError("重复 version_id 未失败")
        require(repository_files(iso_ledger.root) == before_iso, "重复版本名失败污染了原仓库引用或对象")
        ico = iso_ledger.checkout("Alice", s5.target.container_id)
        s5.edit_target(Path(ico["work_copy"]))
        iv2 = iso_ledger.checkin("Alice", ico["checkout_id"], "iso-v2", "推进至 v2")["version"]
        stale = GitSnapshotStore(iso_ledger.root)
        from storage_backend import GitStagedCommit
        stale_staged = GitStagedCommit(
            commit_oid=iv1["git_commit"], blob_oid=iv1["git_blob"], tree_oid="0" * 40,
            version_id="v1", parent_commit=None, refs_committed=True,
            created_objects=(iso_ledger.root / "gitstore.git" / "objects" / iv1["git_blob"][:2] / iv1["git_blob"][2:],),
        )
        stale.rollback(stale_staged)
        require(run_git(iso_ledger.root / "gitstore.git", "rev-parse", "refs/heads/main") == iv2["git_commit"],
                "过期 rollback 覆盖了已推进的 main")
        require(stale.verify_objects(iv1["git_commit"], iv1["git_blob"]), "过期 rollback 误删了仍在使用的对象")
        print("[PASS] 08 单事务 CAS 拒绝重复版本并防过期 rollback 覆盖新 main 或误删对象")

    print("汇总 8/8 存储后端专项验证通过")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-temp", action="store_true")
    verify(keep=parser.parse_args().keep_temp)
