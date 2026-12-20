"""Command-line entry point for the local ModelLedger prototype."""

import argparse
import json
from pathlib import Path
import sys

if __package__:
    from .ledger_core import Ledger
    from .rhino_adapter import RhinoAdapter
else:
    from ledger_core import Ledger
    from rhino_adapter import RhinoAdapter


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--port", type=int, default=10500)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init")
    init.add_argument("source", type=Path)
    init.add_argument("--owner", default="init")
    init.add_argument("--message", default="初始化主版本")
    record = commands.add_parser("record")
    record.add_argument("source", type=Path, nargs="?")
    record.add_argument("--owner", default="本机设计师")
    record.add_argument("--request-id", required=True)
    record.add_argument("--message", required=True)
    point = commands.add_parser("checkpoint")
    point.add_argument("source", type=Path, nargs="?")
    point.add_argument("--owner", default="本机设计师")
    point.add_argument("--request-id", required=True)
    point.add_argument("--message", required=True)
    point.add_argument("--session")
    point.add_argument("--draft")
    commands.add_parser("status")
    checkout = commands.add_parser("checkout")
    expand = commands.add_parser("expand")
    expand.add_argument("checkout_id")
    for command in (checkout, expand):
        command.add_argument("containers", nargs="*", help="容器 GUID、全路径或唯一名称")
        command.add_argument("--owner", required=True)
        command.add_argument("--structure", action="store_true", help="加入图层结构权限")
    for action in ("release", "checkin"):
        command = commands.add_parser(action)
        command.add_argument("checkout_id")
        command.add_argument("--owner", required=True)
        if action == "checkin":
            command.add_argument("--request-id", required=True)
            command.add_argument("--message", required=True)
    return parser.parse_args()


def execute(args):
    if args.action in ("checkout", "expand") and not (args.containers or args.structure):
        raise ValueError("请选择一个或多个容器，或指定 --structure")
    adapter = RhinoAdapter(args.port)
    ledger = Ledger(args.repo, adapter, version_cache=adapter.version_cache)
    if args.action == "init":
        return ledger.init(args.source.resolve(strict=True), args.owner, args.message)
    if args.action == "status":
        return ledger.status()
    if args.action in ("checkpoint", "record"):
        source = args.source or ledger.status()["working_file"]
        if not source:
            raise ValueError("请指定要存档的模型文件")
        if args.action == "checkpoint":
            return ledger.checkpoint(Path(source), args.owner, args.request_id, args.message,
                                     session=args.session, draft=args.draft)
        return ledger.record(Path(source), args.owner, args.request_id, args.message)
    if args.action == "checkout":
        return ledger.checkout(args.owner, args.containers, include_structure=args.structure)
    if args.action == "expand":
        return ledger.expand_checkout(args.owner, args.checkout_id, args.containers, include_structure=args.structure)
    if args.action == "release":
        return ledger.release(args.owner, args.checkout_id)
    return ledger.checkin(args.owner, args.checkout_id, args.request_id, args.message)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        result = execute(parse_args())
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
