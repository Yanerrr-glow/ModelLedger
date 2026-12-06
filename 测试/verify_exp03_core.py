"""Exercise the three-way branch using a plain mapping model and real ledger files."""

import argparse
import json
from pathlib import Path
import sys

from test_temp import managed_temp_dir


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ledger_core import Comparison, Container, Impact, Ledger, LedgerError


class MappingAdapter:
    def containers(self, snapshot):
        return [Container(key, key, key) for key in self.read(snapshot)]

    def read(self, snapshot):
        return json.loads(snapshot.read_text(encoding="utf-8"))

    def inspect(self, baseline, work):
        base, changed = self.read(baseline), self.read(work)
        return Impact({key: [key] for key in changed if changed[key] != base[key]}, [])

    def compare(self, baseline, work, head, container_id):
        base, edited, latest = (self.read(path)[container_id] for path in (baseline, work, head))
        return Comparison(latest == base, latest == edited, [f"{container_id}: {base} -> {latest}"])

    def apply(self, work, head, container_id, output):
        values = self.read(head)
        values[container_id] = self.read(work)[container_id]
        output.write_text(json.dumps(values), encoding="utf-8")


def verify_core(folder, require):
    adapter = MappingAdapter()
    source = folder / "fake-source.json"
    source.write_text('{"entry": 2400, "facade": 0}', encoding="utf-8")
    outcomes = {}
    for name, head_value in (("conflict", 3200), ("same_result", 4000)):
        ledger = Ledger(folder / f"fake-{name}", adapter)
        ledger.init(source, "fixture", "v1")
        checkout = ledger.checkout("Alice", "entry")
        ledger.checkout("Bob", "facade")
        work = ledger.root / checkout["work_copy"]
        work.write_text('{"entry": 4000, "facade": 0}', encoding="utf-8")

        # Model an imported HEAD with an independent entry change. The normal
        # checkout API would prevent a second local writer from producing this.
        imported = ledger.root / "imported.json"
        imported.write_text(json.dumps({"entry": head_value, "facade": 1}), encoding="utf-8")
        with ledger._locked():
            v2 = ledger._stash(ledger._read(), imported, "v2", "fixture", "模拟外部主版本")
        before = ledger.status()
        try:
            result = ledger.checkin("Alice", checkout["checkout_id"], f"fake-{name}", name)
        except LedgerError as exc:
            require(name == "conflict" and "三方冲突" in str(exc), str(exc))
            require(ledger.status() == before and adapter.read(work)["entry"] == 4000, "冲突后状态变动")
            outcomes[name] = {"error": str(exc), "head": "v2"}
        else:
            version = result["version"]
            require(name == "same_result" and version["parent_id"] == "v2"
                    and version["sha256"] == v2["sha256"] and ledger.status()["head"] == "v3"
                    and [row["owner"] for row in ledger.status()["checkouts"]] == ["Bob"], "同结果分支异常")
            require(ledger.checkin("Alice", checkout["checkout_id"], f"fake-{name}", name)["replayed"],
                    "同结果分支重试创建重复提交")
            outcomes[name] = result
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()

    def require(condition, message):
        if not condition:
            raise RuntimeError(message)

    with managed_temp_dir("verify_exp03_core", keep=args.keep_temp) as folder:
        results = verify_core(folder, require)
        (folder / "core-comparison.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print("[PASS] 三方冲突与同结果分支")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
