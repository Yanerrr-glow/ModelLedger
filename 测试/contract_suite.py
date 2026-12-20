"""Run the §5.1 and version-tree ledger contract checks with a native or mapping adapter.

Run directly for the standard-library mapping fixture. To test another host,
call run_contract_suite(adapter, make_scenario). The factory receives a fresh
directory for each scenario and returns a Scenario with native-file editors.
The suite uses the public Ledger API except for deliberately imported heads
and fault injection. It returns a process-style status (0 for all checks).
"""

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import sys
import traceback
from unittest.mock import Mock, patch

from test_temp import managed_temp_dir

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import ledger_core
from ledger_core import (
    COLLABORATION_OPTIMISTIC, COLLABORATION_PESSIMISTIC, Adapter, CheckResult,
    Comparison, Container, Impact, Ledger, LedgerBlocked, LedgerConflict, LedgerError, sha256,
)


@dataclass(frozen=True)
class Scenario:
    """A source with two distinct stable IDs sharing an ambiguous selector.

    Each edit callback takes a path and edits it in place. edit_target and
    edit_alternative produce different results for target only. edit_other
    changes other only. edit_blocked triggers Impact.blockers. rename_target
    retains target's ID and supplies a different, unique display path.
    """

    source: Path
    target: Container
    other: Container
    ambiguous_selector: str
    edit_target: Callable[[Path], None]
    edit_alternative: Callable[[Path], None]
    edit_other: Callable[[Path], None]
    edit_blocked: Callable[[Path], None]
    rename_target: Callable[[Path], None]


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def rejected(call, *terms, error=LedgerError):
    try:
        call()
    except error as exc:
        require(all(term in str(exc) for term in terms), f"预期错误含 {terms!r}，实际为 {exc}")
        return
    raise AssertionError(f"操作应被拒绝，预期 {error} {terms!r}")


def repository_files(root, *, exclude_staging=False):
    return {path.relative_to(root).as_posix(): sha256(path) if path.is_file() else None
            for path in root.rglob("*")
            if not (exclude_staging and path.relative_to(root).parts[0].startswith("stage-"))}


def preserves(ledger, call, *terms, error=LedgerError):
    before = repository_files(ledger.root)
    rejected(call, *terms, error=error)
    require(repository_files(ledger.root) == before, "失败改变了仓库文件、目录或工作副本")


def work(row):
    return Path(row["work_copy"])


def snapshot(row):
    return Path(row["snapshot"])


def commit(ledger, row, request="request", message="提交", *, owner=None):
    return ledger.checkin(owner if owner is not None else row["owner"], row["checkout_id"], request, message)


def start(directory, adapter, make_scenario, label):
    folder = directory / label
    folder.mkdir()
    scenario = make_scenario(folder)
    ledger = Ledger(folder / "repo", Mock(spec=Adapter, wraps=adapter))
    source_digest = sha256(scenario.source)
    initial = ledger.init(scenario.source, "fixture", "初始版本")
    require(initial["version_id"] == "v1" and initial["parent_id"] is None
            and initial["request_id"] is None and initial["checkout_id"] is None
            and initial["sha256"] == sha256(snapshot(initial)) == sha256(scenario.source) == source_digest,
            "初始版本或源文件字节不符")
    return ledger, scenario, initial


def pair(ledger, scenario, *, edit=True):
    alice = ledger.checkout("Alice", scenario.target.container_id)
    bob = ledger.checkout("Bob", scenario.other.container_id)
    if edit:
        scenario.edit_target(work(alice))
        scenario.edit_other(work(bob))
    return alice, bob


def import_head(ledger, initial, edit=None, *, source=None):
    """Inject an independently updated head that normal exclusive checkout prevents."""
    path = snapshot(initial)
    with ledger._locked(), ledger._staging(f"imported{path.suffix}") as (candidate,):
        shutil.copyfile(source if source is not None else path, candidate)
        if edit is not None:
            edit(candidate)
        state = ledger._read()
        return ledger._stash(state, candidate, "v2", "fixture", "模拟外部主版本")


def check_history(ledger, *expected):
    status = ledger.status()
    require(status["versions"] == list(expected) and status["head"] == expected[-1]["version_id"],
            "主版本或历史记录不符")
    require(all(sha256(snapshot(row)) == row["sha256"] for row in expected), "历史快照字节发生变化")


def check_commit(ledger, row, result, parent, version_id, request, message="提交"):
    version = result["version"]
    status = ledger.status()
    require(result["replayed"] is False and version["version_id"] == status["head"] == version_id
            and version["parent_id"] == parent and version["committer"] == row["owner"]
            and version["request_id"] == request and version["checkout_id"] == row["checkout_id"]
            and version["message"] == message and version == status["versions"][-1]
            and row not in status["checkouts"], "版本推进、请求落账或释放锁不符")
    return version


def check_merged(adapter, initial, latest, *rows):
    for row in rows:
        base = snapshot(initial)
        key = row["container_id"]
        comparison = adapter.compare(base, work(row), snapshot(latest), key)
        require(comparison.head_equals_work and not comparison.head_equals_base,
                f"最终版本缺失签入的容器变更 {key}")


def initialization(start_case):
    ledger, scenario, initial = start_case("init")
    source_digest = sha256(scenario.source)
    preserves(ledger, lambda: ledger.init(scenario.source, "other", "重复"), "已初始化")
    require(sha256(scenario.source) == source_digest, "重复初始化修改了源文件")
    alice = ledger.checkout("Alice", scenario.target.container_id)
    scenario.edit_target(work(alice))
    current = import_head(ledger, initial, scenario.edit_other)
    for record in (initial, current):
        path = snapshot(record)
        original = path.read_bytes()
        try:
            path.write_bytes(original + b"tampered")
            preserves(ledger, lambda: commit(ledger, alice), "SHA-256", record["version_id"])
            if record == current:
                preserves(ledger, lambda: ledger.checkout("Bob", scenario.other.container_id), "SHA-256", "v2")
        finally:
            path.write_bytes(original)
    check_history(ledger, initial, current)


def exclusivity(start_case):
    ledger, scenario, initial = start_case("checkout")
    target = scenario.target
    preserves(ledger, lambda: ledger.checkout("Alice", scenario.ambiguous_selector), "歧义")
    alice = ledger.checkout("Alice", target.path)
    require(alice["container_id"] == target.container_id and alice["baseline"] == "v1"
            and sha256(work(alice)) == initial["sha256"], "签出未生成完整基线副本")
    for owner in ("Alice", "Bob"):
        preserves(ledger, lambda: ledger.checkout(owner, target.container_id),
                  "Alice", target.container_id, "v1")
    current = import_head(ledger, initial, scenario.rename_target)
    renamed, = [row for row in ledger.adapter.containers(snapshot(current))
                if row.container_id == target.container_id]
    require(renamed.path != target.path, "改名控制样本未更改路径")
    preserves(ledger, lambda: ledger.checkout("Bob", renamed.path), "Alice", target.container_id, "v1")
    require(ledger.release("Alice", alice["checkout_id"]) == alice, "改名后无法释放原签出")
    preserves(ledger, lambda: ledger.checkout("Bob", target.path), "未找到")
    bob = ledger.checkout("Bob", renamed.path)
    require(bob["container_id"] == target.container_id and bob["container_path"] == renamed.path
            and bob["baseline"] == "v2", "改名后的签出身份或基线不符")


def release_and_ownership(start_case):
    ledger, scenario, initial = start_case("ownership")
    alice = ledger.checkout("Alice", scenario.target.container_id)
    scenario.edit_target(work(alice))
    digest = sha256(work(alice))
    preserves(ledger, lambda: ledger.release("Bob", alice["checkout_id"]), "Bob", alice["checkout_id"])
    preserves(ledger, lambda: commit(ledger, alice, owner="Bob"), "Bob", alice["checkout_id"])
    require(ledger.release("Alice", alice["checkout_id"]) == alice, "释放返回的签出记录不符")
    require(ledger.status()["checkouts"] == [] and sha256(work(alice)) == digest, "释放损坏了工作副本")
    preserves(ledger, lambda: ledger.release("Alice", alice["checkout_id"]), "未持有")
    preserves(ledger, lambda: commit(ledger, alice), "未持有")
    bob = ledger.checkout("Bob", scenario.target.container_id)
    require(bob["container_id"] == alice["container_id"] and bob["checkout_id"] != alice["checkout_id"]
            and work(bob) != work(alice) and sha256(work(bob)) == initial["sha256"]
            and sha256(work(alice)) == digest, "接手未生成独立工作副本")
    check_history(ledger, initial)


def no_change(start_case):
    ledger, scenario, initial = start_case("no-change")
    alice = ledger.checkout("Alice", scenario.target.container_id)
    preserves(ledger, lambda: commit(ledger, alice), "签出容器无变更")
    ledger.adapter.compare.assert_not_called()
    ledger.adapter.apply.assert_not_called()
    copy = work(alice)
    original = copy.read_bytes()
    copy.unlink()
    preserves(ledger, lambda: commit(ledger, alice), "工作副本缺失")
    copy.write_bytes(b"not a native model")
    preserves(ledger, lambda: commit(ledger, alice), error=(RuntimeError, ValueError, OSError))
    copy.write_bytes(original)
    check_history(ledger, initial)


def interleaving(start_case):
    finals = []
    for reverse in (False, True):
        ledger, scenario, initial = start_case(f"interleaving-{reverse}")
        alice, bob = pair(ledger, scenario)
        first, second = (bob, alice) if reverse else (alice, bob)
        hashes = {work(row): sha256(work(row)) for row in (alice, bob)}
        v2 = check_commit(ledger, first, commit(ledger, first, "first"), "v1", "v2", "first")
        check_history(ledger, initial, v2)
        require(ledger.status()["checkouts"] == [second], "首次提交释放了其他签出")
        v3 = check_commit(ledger, second, commit(ledger, second, "second"), "v2", "v3", "second")
        check_history(ledger, initial, v2, v3)
        check_merged(ledger.adapter, initial, v3, alice, bob)
        require(hashes == {path: sha256(path) for path in hashes}, "签入修改了工作副本")
        finals.append(snapshot(v3))
    difference = ledger.adapter.inspect(*finals)
    require(not difference.affected and not difference.blockers, f"正反序最终模型有差异 {difference}")


def blockers(start_case):
    ledger, scenario, _ = start_case("guards")
    alice = ledger.checkout("Alice", scenario.target.container_id)
    scenario.edit_other(work(alice))
    preserves(ledger, lambda: commit(ledger, alice), "签入被阻断", "未签出的容器",
              scenario.other.container_id)
    shutil.copyfile(snapshot(ledger.status()["versions"][0]), work(alice))
    scenario.edit_blocked(work(alice))
    initial = ledger.status()["versions"][0]
    impact = ledger.adapter.inspect(snapshot(initial), work(alice))
    require(impact.blockers, "宿主阻断控制样本未触发 Impact.blockers")
    preserves(ledger, lambda: commit(ledger, alice), "签入被阻断", impact.blockers[0])
    ledger.adapter.compare.assert_not_called()
    ledger.adapter.apply.assert_not_called()


def three_way(start_case):
    for base_equal, work_equal in ((True, False), (False, False), (False, True), (True, True)):
        ledger, scenario, initial = start_case(f"three-way-{base_equal}-{work_equal}")
        alice = ledger.checkout("Alice", scenario.target.container_id)
        scenario.edit_target(work(alice))
        key = alice["container_id"]
        if work_equal and not base_equal:
            v2 = import_head(ledger, initial, source=work(alice))
        elif not base_equal:
            v2 = import_head(ledger, initial, scenario.edit_alternative)
        else:
            v2 = import_head(ledger, initial, scenario.edit_other)
        comparison = ledger.adapter.compare(snapshot(initial), work(alice), snapshot(v2), key)
        if base_equal and work_equal:
            # A genuine target edit makes True/True unreachable for a consistent
            # adapter. Inject both flags to verify the core's branch precedence.
            ledger.adapter.compare.return_value = Comparison(True, True, [])
        else:
            require((comparison.head_equals_base, comparison.head_equals_work) == (base_equal, work_equal),
                    f"三方控制样本比较结果不符 {comparison}")
        if not (base_equal or work_equal):
            require(comparison.details, "宿主未提供冲突说明")
            preserves(ledger, lambda: commit(ledger, alice), "三方冲突", key, alice["container_path"],
                      comparison.details[0])
            ledger.adapter.apply.assert_not_called()
            check_history(ledger, initial, v2)
            continue
        result = check_commit(ledger, alice, commit(ledger, alice), "v2", "v3", "request")
        if work_equal:
            ledger.adapter.apply.assert_not_called()
            require(result["sha256"] == v2["sha256"], "同结果分支未复制当前主版本")
        else:
            ledger.adapter.apply.assert_called_once()
            check_merged(ledger.adapter, initial, result, alice)
        check_history(ledger, initial, v2, result)


def idempotency(start_case):
    ledger, scenario, initial = start_case("replay")
    alice, bob = pair(ledger, scenario)
    before = repository_files(ledger.root)
    rejected(lambda: ledger.checkin(alice["owner"], alice["checkout_id"], message="提交"), error=TypeError)
    require(repository_files(ledger.root) == before, "缺少请求 ID 改变了仓库")
    for invalid in ("", " \t", None):
        preserves(ledger, lambda: commit(ledger, alice, invalid), "必须提供 request_id")
    original = check_commit(ledger, alice, commit(ledger, alice), "v1", "v2", "request")
    ledger.adapter.reset_mock()
    before = repository_files(ledger.root)
    require(commit(ledger, alice) == {"version": original, "replayed": True}, "同参数请求未重放原结果")
    require(repository_files(ledger.root) == before and not ledger.adapter.mock_calls,
            "重放修改了仓库或调用了宿主")
    for invalid in (lambda: commit(ledger, {**alice, "checkout_id": bob["checkout_id"]}),
                    lambda: commit(ledger, alice, owner="Bob"),
                    lambda: commit(ledger, alice, message="改说明")):
        preserves(ledger, invalid, "request_id 已用于其他提交")
    next_version = check_commit(ledger, bob, commit(ledger, bob, "next"), "v2", "v3", "next")
    require(commit(ledger, alice) == {"version": original, "replayed": True}, "推进后未重放原历史版本")
    check_history(ledger, initial, original, next_version)


def publication_failure(start_case):
    ledger, scenario, initial = start_case("publish-fault")
    replace = ledger_core.os.replace

    def fail_replace(source, target):
        if target == ledger.state_path:
            require(Path(source).is_file(), "故障注入未到达状态替换点")
            raise OSError("模拟原子替换前故障")
        return replace(source, target)

    with patch.object(ledger_core.os, "replace", side_effect=fail_replace):
        preserves(ledger, lambda: ledger.checkout("Alice", scenario.target.container_id),
                  "模拟原子替换前故障", error=OSError)
    alice = ledger.checkout("Alice", scenario.target.container_id)
    scenario.edit_target(work(alice))

    def fail_apply(work_input, head, container_id, output):
        output.write_bytes(b"partial candidate")
        raise RuntimeError("模拟 apply 写入后故障")

    ledger.adapter.apply.side_effect = fail_apply
    preserves(ledger, lambda: commit(ledger, alice), "模拟 apply 写入后故障", error=RuntimeError)
    ledger.adapter.apply.side_effect = lambda *args: None
    preserves(ledger, lambda: commit(ledger, alice), "未生成有效候选")
    ledger.adapter.apply.side_effect = None
    with patch.object(ledger_core.os, "replace", side_effect=fail_replace):
        preserves(ledger, lambda: commit(ledger, alice), "模拟原子替换前故障", error=OSError)
    result = check_commit(ledger, alice, commit(ledger, alice), "v1", "v2", "request")
    check_history(ledger, initial, result)


def concurrent_recheck(start_case):
    ledger, scenario, initial = start_case("head-race")
    alice, bob = pair(ledger, scenario)
    real_apply = ledger.adapter.apply._mock_wraps
    race = {}

    def advance_head(*args):
        real_apply(*args)
        other_process = Ledger(ledger.root, real_adapter)
        race["v2"] = check_commit(other_process, bob, commit(other_process, bob, "winner"), "v1", "v2", "winner")
        # Exclude the active staging tree before opening its exclusive Windows lease.
        race["files"] = repository_files(ledger.root, exclude_staging=True)

    real_adapter = ledger.adapter._mock_wraps
    ledger.adapter.apply.side_effect = advance_head
    rejected(lambda: commit(ledger, alice), "预期 v1，实际 v2", "请重试")
    require(repository_files(ledger.root) == race["files"] and ledger.status()["checkouts"] == [alice],
            "旧候选改变了抢跑后状态、锁、快照或工作副本")
    ledger.adapter.apply.side_effect = None
    v3 = check_commit(ledger, alice, commit(ledger, alice), "v2", "v3", "request")
    check_history(ledger, initial, race["v2"], v3)
    check_merged(ledger.adapter, initial, v3, alice, bob)

    ledger, scenario, initial = start_case("work-race")
    alice = ledger.checkout("Alice", scenario.target.container_id)
    scenario.edit_target(work(alice))
    real_apply = ledger.adapter.apply._mock_wraps
    before = repository_files(ledger.root)

    def edit_during_apply(*args):
        real_apply(*args)
        scenario.edit_alternative(work(alice))

    ledger.adapter.apply.side_effect = edit_during_apply
    rejected(lambda: commit(ledger, alice), "签入期间工作副本发生变化")
    new_digest = sha256(work(alice))
    relative = work(alice).relative_to(ledger.root).as_posix()
    require(new_digest != before[relative] and repository_files(ledger.root) == {**before, relative: new_digest},
            "工作副本变化时丢失用户编辑或改变仓库")
    ledger.adapter.apply.side_effect = None
    v2 = check_commit(ledger, alice, commit(ledger, alice), "v1", "v2", "request")
    check_history(ledger, initial, v2)
    check_merged(ledger.adapter, initial, v2, alice)


def optimistic_work(initial, label, edit):
    base = snapshot(initial)
    path = base.parents[2] / f"{label}{base.suffix}"
    shutil.copyfile(base, path)
    edit(path)
    return path


def declare_optimistic(ledger):
    ledger.adapter.collaboration_models = lambda: (COLLABORATION_PESSIMISTIC, COLLABORATION_OPTIMISTIC)


def optimistic_commit(ledger, initial, path, target, owner="Alice", request="optimistic"):
    return ledger.commit_optimistic(owner, initial["version_id"], path, target.container_id, request, "乐观提交")


def collaboration_models(start_case):
    outcomes = []
    for reverse in (False, True):
        ledger, scenario, initial = start_case(f"optimistic-order-{reverse}")
        alice = optimistic_work(initial, "alice", scenario.edit_target)
        bob = optimistic_work(initial, "bob", scenario.edit_other)
        edits = [("Alice", alice, scenario.target), ("Bob", bob, scenario.other)]
        submit = lambda: optimistic_commit(ledger, initial, alice, scenario.target)
        preserves(ledger, submit, "不支持乐观提交", error=LedgerBlocked)
        row = ledger.checkout("Alice", scenario.target.container_id)
        ledger.adapter.collaboration_models = (COLLABORATION_OPTIMISTIC,)
        preserves(ledger, lambda: ledger.checkout("Bob", scenario.other.container_id),
                  "宿主适配器不支持悲观签出", error=LedgerBlocked)
        preserves(ledger, lambda: ledger.expand_checkout("Alice", row["checkout_id"],
                                                         scenario.other.container_id),
                  "宿主适配器不支持悲观签出", error=LedgerBlocked)
        ledger.release("Alice", row["checkout_id"])
        declare_optimistic(ledger)
        versions = [initial]
        for owner, path, target in reversed(edits) if reverse else edits:
            result = optimistic_commit(ledger, initial, path, target, owner, owner)
            versions.append(check_commit(ledger, {"owner": owner, "checkout_id": None},
                                         result, versions[-1]["version_id"], f"v{len(versions) + 1}",
                                         owner, "乐观提交"))
        check_history(ledger, *versions)
        require(not ledger.status()["checkouts"], "乐观提交产生了签出锁")
        outcomes.append(snapshot(versions[-1]))
        for owner, path, target in edits:
            require(ledger.adapter.compare(snapshot(initial), path, outcomes[-1], target.container_id)
                    .head_equals_work, "乐观合并丢失变更")
        before = repository_files(ledger.root)
        replay = optimistic_commit(ledger, initial, alice, scenario.target, request="Alice")
        require(replay == {"version": versions[2 if reverse else 1], "replayed": True}
                and repository_files(ledger.root) == before, "乐观请求未原样重放")
        preserves(ledger, lambda: optimistic_commit(ledger, initial, bob, scenario.other, request="Alice"),
                  "request_id 已用于其他提交", error=LedgerConflict)
        alternative = optimistic_work(initial, "alternative", scenario.edit_alternative)
        preserves(ledger, lambda: optimistic_commit(ledger, initial, alternative, scenario.target),
                  "三方冲突", error=LedgerConflict)
        apply_count = ledger.adapter.apply.call_count
        same = submit()["version"]
        require(same["sha256"] == versions[-1]["sha256"] and ledger.adapter.apply.call_count == apply_count,
                "同结果乐观提交未复用 HEAD")
        shutil.copyfile(alternative, alice)
        changed_digest = sha256(alice)
        preserves(ledger, lambda: optimistic_commit(ledger, initial, alice, scenario.target, request="Alice"),
                  "request_id 已用于其他提交", error=LedgerConflict)
        require(sha256(alice) == changed_digest, "重放冲突修改了乐观工作文件")
    for target in (scenario.target, scenario.other):
        require(ledger.adapter.compare(snapshot(initial), outcomes[0], outcomes[1], target.container_id)
                .head_equals_work, "乐观提交正反序结果不同")

    ledger, scenario, initial = start_case("optimistic-race")
    declare_optimistic(ledger)
    alice = optimistic_work(initial, "alice", scenario.edit_target)
    bob = optimistic_work(initial, "bob", scenario.edit_other)
    original_apply = ledger.adapter.apply
    concurrent = []

    def advance_head(*args):
        original_apply.side_effect = None
        concurrent.append(optimistic_commit(ledger, initial, bob, scenario.other, "Bob", "race")["version"])
        original_apply(*args)

    original_apply.side_effect = advance_head
    before = sha256(alice), sha256(bob)
    rejected(lambda: optimistic_commit(ledger, initial, alice, scenario.target),
             "HEAD 已推进", error=LedgerConflict)
    check_history(ledger, initial, *concurrent)
    require(before == (sha256(alice), sha256(bob)), "CAS 冲突修改了工作文件")
    merged = optimistic_commit(ledger, initial, alice, scenario.target)["version"]
    check_merged(ledger.adapter, initial, merged, {"work_copy": alice, "container_id": scenario.target.container_id},
                 {"work_copy": bob, "container_id": scenario.other.container_id})


def post_merge_check(start_case):
    for optimistic in (False, True):
        ledger, scenario, initial = start_case(f"post-merge-check-{optimistic}")
        if optimistic:
            declare_optimistic(ledger)
            path = optimistic_work(initial, "alice", scenario.edit_target)
            submit = lambda: optimistic_commit(ledger, initial, path, scenario.target)
        else:
            row = ledger.checkout("Alice", scenario.target.container_id)
            path = work(row)
            scenario.edit_target(path)
            submit = lambda: commit(ledger, row)
        digest = sha256(path)
        ledger.adapter.check = Mock(return_value=CheckResult(False, details=["规范未通过"]))
        preserves(ledger, submit, "规范未通过", error=LedgerBlocked)
        ledger.adapter.check.return_value = CheckResult(True, blockers=["共享资源依赖缺失"])
        preserves(ledger, submit, "共享资源依赖缺失", error=LedgerBlocked)
        _, kwargs = ledger.adapter.check.call_args
        require(kwargs == {"baseline": snapshot(initial), "head": snapshot(initial),
                           "scope": [scenario.target.container_id]}, "检查未收到正确的上下文")

        def tamper(candidate, **kwargs):
            candidate.write_bytes(b"tampered candidate")
            return CheckResult(True)

        ledger.adapter.check.side_effect = tamper
        preserves(ledger, submit, "合并后检查期间候选快照发生变化")
        ledger.adapter.check.side_effect = None
        allowed = CheckResult(True, warnings=["建议优化命名"])
        ledger.adapter.check.return_value = allowed

        recheck_inputs = ledger._recheck_inputs

        def tamper_before_publish(*args):
            recheck_inputs(*args)
            (candidate,) = ledger.adapter.check.call_args.args
            tamper(candidate)

        with patch.object(ledger, "_recheck_inputs", side_effect=tamper_before_publish):
            preserves(ledger, submit, "发布前候选快照发生变化")

        head = import_head(ledger, initial, source=path)
        ledger.adapter.check.reset_mock()
        ledger.adapter.apply.reset_mock()
        ledger.adapter.check.return_value = CheckResult(False, details=["同结果候选检查"])
        preserves(ledger, submit, "同结果候选检查", error=LedgerBlocked)
        ledger.adapter.check.return_value = allowed
        result = submit()
        require(result["version"]["parent_id"] == head["version_id"]
                and result["version"]["sha256"] == head["sha256"]
                and ledger.adapter.check.call_count == 2 and ledger.adapter.apply.call_count == 0
                and sha256(path) == digest and not ledger.status()["checkouts"], "检查放行后提交状态不符")


def mixed_collaboration(start_case):
    ledger, scenario, initial = start_case("mixed-collaboration")
    declare_optimistic(ledger)
    alice = optimistic_work(initial, "alice", scenario.edit_target)
    submit = lambda: optimistic_commit(ledger, initial, alice, scenario.target)
    locked = ledger.checkout("Bob", scenario.target.container_id)
    preserves(ledger, submit, "Bob", scenario.target.container_id, "v1", error=LedgerConflict)
    ledger.release("Bob", locked["checkout_id"])

    # A checkout can begin while the candidate is being checked outside the repository lock.
    def acquire_checkout(*args, **kwargs):
        ledger.checkout("Bob", scenario.target.container_id)
        return CheckResult(True)

    ledger.adapter.check = acquire_checkout
    before = sha256(alice)
    rejected(submit, "Bob", scenario.target.container_id, error=LedgerConflict)
    check_history(ledger, initial)
    (locked,) = ledger.status()["checkouts"]
    require(sha256(alice) == before and sha256(work(locked)) == initial["sha256"], "混合锁冲突破坏了副本")
    ledger.adapter.check = None
    bob = optimistic_work(initial, "other", scenario.edit_other)
    optimistic_commit(ledger, initial, bob, scenario.other, "Carol", "independent")
    require(ledger.status()["checkouts"] == [locked], "无关乐观提交改变了原签出锁")
    ledger.release("Bob", locked["checkout_id"])
    require(submit()["version"]["version_id"] == "v3", "释放悲观锁后乐观提交未恢复")


def tree_history(start_case):
    from datetime import datetime, timedelta, timezone
    ledger, scenario, initial = start_case("tree")
    path = scenario.source
    scenario.edit_target(path)
    point = ledger.checkpoint(path, "Alice", "pre", "before")["version"]
    require(point["version_id"] == "v1.1" and "git_commit" not in point, point)
    ledger.edit_node("v1.1", "Alice", dict(message="renamed", pinned=True))
    require(ledger.checkpoint(path, "Alice", "pre", "before")["replayed"], "编辑后未重放")
    published = ledger.record(path, "Alice", "submit", "A")["version"]
    require(published["version_id"] == "v2" and published["parent_id"] == "v1.1", published)
    ledger.edit_node("v2", "Alice", dict(message="A1"))
    require(ledger.record(path, "Alice", "submit", "A")["replayed"], "原说明重放失败")
    rejected(lambda: ledger.edit_node("v1.1", "Alice", dict(parent_id="v2")), "环")
    with ledger._locked():
        state = ledger._read()
        state["head"] = "v1"
        state["tombstones"] = ["v3"]
        ledger._save(state)
    scenario.edit_alternative(path)
    with patch.object(ledger, "_save", side_effect=OSError("disk full")):
        rejected(lambda: ledger.record(path, "Alice", "branch", "B"), "disk full", error=OSError)
    branch = ledger.record(path, "Alice", "branch", "B")["version"]
    require(branch["parent_id"] == "v1" and branch["version_id"] == "v4", branch)
    if "git_commit" in branch:
        git = ledger._git_store()
        require(git._run(["rev-parse", "main^"]).stdout.decode().strip() == initial["git_commit"], "分支 Git 父提交错误")
        require(git._run(["rev-parse", "refs/modelledger/versions/v2"]).stdout.decode().strip()
                == published["git_commit"], "旧分支丢失")
        require(b"v1.1" not in git._run(["show-ref"]).stdout, "检查点写入 Git")
    later = datetime.now(timezone.utc) + timedelta(days=8)
    require(not ledger.clean_checkpoints([], now=later), "误删钉住节点")
    ledger.edit_node("v1.1", "Alice", dict(pinned=False))
    require(not ledger.clean_checkpoints(["v1.1"], now=later), "误删引用节点")
    require(not ledger.clean_checkpoints([]), "提前清理")
    require(ledger.clean_checkpoints([], now=later) == ["v1.1"], "未清理到期检查点")
    require(not snapshot(point).exists() and snapshot(published).exists(), "快照清理范围错误")


CHECKS = (
    ("初始化与快照锁定", initialization),
    ("排他签出、歧义拒绝与改名", exclusivity),
    ("撤销与权限隔离", release_and_ownership),
    ("无变更与无效工作副本拒绝", no_change),
    ("正反序交错签入等价", interleaving),
    ("越界与宿主阻断保护", blockers),
    ("同容器三方真值表", three_way),
    ("请求幂等与防误用", idempotency),
    ("候选与发布故障保全", publication_failure),
    ("HEAD 与工作副本并发重检", concurrent_recheck),
    ("协作模型声明与悲观拒绝乐观提交", collaboration_models),
    ("合并后检查环节（check）兜底阻断与放行", post_merge_check),
    ("混合协作保护", mixed_collaboration),
    ("版本树分叉、检查点生命周期与发布回滚", tree_history),
)


def run_contract_suite(adapter, make_scenario, *, directory=None, keep=False):
    """Run all checks in isolated temporary directories and print a report."""
    passed = 0
    for number, (name, check) in enumerate(CHECKS, start=1):
        try:
            with managed_temp_dir("contract-suite", base_dir=directory, keep=keep) as temp:
                def start_case(label):
                    return start(temp, adapter, make_scenario, label)

                check(start_case)
        except Exception:
            print(f"[FAIL] {number:02d} {name}", flush=True)
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {number:02d} {name}", flush=True)
    print(f"汇总 {passed}/{len(CHECKS)} 通过", flush=True)
    return int(passed != len(CHECKS))


class MappingAdapter:
    """Reference adapter using stable keys and JSON as the native file format."""

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def write(path, model):
        path.write_text(json.dumps(model, ensure_ascii=False), encoding="utf-8")

    def containers(self, snapshot):
        return [Container(key, row["name"], row["path"])
                for key, row in self.read(snapshot)["containers"].items()]

    def inspect(self, baseline, work):
        base, edited = (self.read(path) for path in (baseline, work))
        before, after = base["containers"], edited["containers"]
        affected = {key: [f'{(after.get(key) or before[key])["path"]} ({key}) 已修改']
                    for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        blockers = []
        if base["shared"] != edited["shared"]:
            blockers.append("全局共享资源发生变化")
        return Impact(affected, blockers)

    def compare(self, baseline, work, head, container_id):
        def content(path):
            model = self.read(path)
            return model["containers"].get(container_id), model["shared"]

        base, edited, latest = (content(path) for path in (baseline, work, head))
        return Comparison(latest == base, latest == edited, [f"{container_id}: {base!r} -> {latest!r}"])

    def apply(self, work, head, container_id, output):
        model = self.read(head)
        model["containers"][container_id] = self.read(work)["containers"][container_id]
        try:
            self.write(output, model)
            require(self.read(output) == model, "映射候选重读校验失败")
        except Exception:
            output.unlink(missing_ok=True)
            raise


def mapping_scenario(folder):
    target = Container("entry-id", "Panel", "Entry::Panel")
    other = Container("facade-id", "Panel", "Facade::Panel")
    source = folder / "source.json"
    model = {"containers": {row.container_id: {"name": row.name, "path": row.path, "value": 0}
                            for row in (target, other)}, "shared": False}
    MappingAdapter.write(source, model)

    def edit(model_path, key=None, **changes):
        model = MappingAdapter.read(model_path)
        fields = model if key is None else model["containers"][key]
        fields.update(changes)
        MappingAdapter.write(model_path, model)

    return Scenario(source, target, other, "panel",
                    lambda path: edit(path, target.container_id, value=1),
                    lambda path: edit(path, target.container_id, value=2),
                    lambda path: edit(path, other.container_id, value=3),
                    lambda path: edit(path, shared=True),
                    lambda path: edit(path, target.container_id, name="Renamed", path="Entry::Renamed"))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run_contract_suite(MappingAdapter(), mapping_scenario, keep=args.keep_temp))
