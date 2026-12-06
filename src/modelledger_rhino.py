"""Local Rhino adapter CLI. All successful commands print UTF-8 JSON."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

if __package__:
    from .rhino_host import run
else:
    from rhino_host import run


HOST_SOURCE = Path(__file__).with_name("rhino_file3dm.py")


class RestoreBlocked(ValueError):
    pass


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def parse_args():
    parser = argparse.ArgumentParser(description="ModelLedger 本地 Rhino 3dm 图层实验")
    parser.add_argument("--port", type=int, default=10500, help="本机 RhinoAI 监听端口")
    commands = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("layers", "按 Layer.Id 对照图层"),
        ("diff", "按 ObjectId 比较选定图层并列出块依赖"),
        ("restore", "恢复旧层中的对象到目标文件副本"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("old", type=Path, help="源 3dm")
        command.add_argument("new", type=Path, help="目标 3dm")
        if name != "layers":
            command.add_argument("--layer", required=True, help="图层 GUID、全路径或唯一名称")
        if name == "restore":
            mode = command.add_mutually_exclusive_group(required=True)
            mode.add_argument("--preview", action="store_true", help="只预览写回动作和阻断原因")
            mode.add_argument("--output", type=Path, help="新建的 3dm 输出路径")
    return parser.parse_args()


def execute(args, *, source=None):
    if source is None:
        source = HOST_SOURCE.read_text(encoding="utf-8")
    old, new = args.old.resolve(strict=True), args.new.resolve(strict=True)
    request = {"action": args.action, "old": str(old), "new": str(new),
               "layer": getattr(args, "layer", None)}
    output = getattr(args, "output", None)
    if output is None:
        return run(args.port, source, request)

    output = output.absolute()
    if os.path.lexists(output):
        raise FileExistsError("输出必须是尚不存在的 .3dm 路径")
    if output.suffix.lower() != ".3dm":
        raise ValueError("输出必须是尚不存在的 .3dm 路径")
    before = {path: sha256(path) for path in (old, new)}
    expected = getattr(args, "expected_hashes", None)
    if expected is not None and before != expected:
        raise ValueError("模型在预览之后有变化，请重新预览恢复")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Let the Rhino process and the CLI both use the directory's inherited ACL.
    work = output.parent / f"modelledger-stage-{uuid4().hex}"
    work.mkdir()
    stage = work / "candidate.3dm"
    try:
        result = run(args.port, source, {**request, "stage": str(stage)})
        if not result["can_execute"]:
            raise RestoreBlocked("写回被阻断，" + "；".join(result["blockers"]))
        after = {path: sha256(path) for path in before}
        if before != after:
            raise RuntimeError("运行期间源文件发生变化，候选文件未发布")
        # Publish without replacing an output claimed by another writer.
        if os.name == "nt":
            stage.rename(output)
        else:
            os.link(stage, output)
    finally:
        stage.unlink(missing_ok=True)
        work.rmdir()
    return {**result, "output": str(output),
            "inputs_sha256": {str(path): digest for path, digest in after.items()}}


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
