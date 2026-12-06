"""Keep failed test runs available and remove successful disposable runs."""

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import stat
import sys
from tempfile import mkdtemp


RUNS_DIR = Path(__file__).resolve().parents[1] / "temp" / "runs"


def _force_remove(func, path, exc):
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    func(path)


def release_rhino_active_doc(port, run_dir):
    """Switch Rhino away from any disposable file inside `run_dir` so cleanup avoids WinError 32."""
    if not port:
        return
    root = Path(__file__).resolve().parents[1]
    fallback = root / "数据" / "public" / "exp01_local_layer_restore" / "V1.3dm"
    if not fallback.is_file():
        return
    src_dir = str(root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    try:
        import rhino_host
    except ImportError:
        return
    script = """
import json, time
from pathlib import Path
import Rhino

def run_request(req):
    run_dir = Path(req["run_dir"]).resolve()
    target = Path(req["fallback"]).resolve()
    reply = Path(req["reply"])
    doc = Rhino.RhinoDoc.ActiveDoc
    if doc is None or not doc.Path:
        return {"switched": False}
    try:
        active = Path(doc.Path).resolve()
    except OSError:
        return {"switched": False}
    if not active.is_relative_to(run_dir):
        return {"switched": False}

    def on_idle(sender, event):
        Rhino.RhinoApp.Idle -= on_idle
        info = {"switched": False}
        try:
            current = Rhino.RhinoDoc.ActiveDoc
            if current is not None and current.Path:
                current.Modified = False
            opened, _ = Rhino.RhinoDoc.Open(str(target))
            info["switched"] = opened is not None
        except Exception as exc:
            info["error"] = str(exc)
        draft = reply.with_suffix(".pending")
        draft.write_text(json.dumps(info), encoding="utf-8")
        draft.rename(reply)

    Rhino.RhinoApp.Idle += on_idle
    return {"scheduled": True}
"""
    import time
    from uuid import uuid4
    reply_dir = root / "temp"
    reply_dir.mkdir(parents=True, exist_ok=True)
    reply = reply_dir / f".rhino-release-{uuid4().hex}.json"
    try:
        resp = rhino_host.run(port, script, {"run_dir": str(Path(run_dir).resolve()),
                                             "fallback": str(fallback), "reply": str(reply)}, timeout=15)
        if resp.get("scheduled"):
            deadline = time.monotonic() + 15
            while not reply.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
    except Exception:
        pass
    finally:
        reply.unlink(missing_ok=True)
        reply.with_suffix(".pending").unlink(missing_ok=True)


@contextmanager
def managed_temp_dir(name, base_dir=None, keep=False, *, output_dir=None, rhino_port=None):
    """Yield a fresh run directory, or preserve a caller-selected output path."""
    if output_dir is not None:
        run_dir = Path(output_dir).resolve()
    else:
        if not name or Path(name).name != name:
            raise ValueError("测试名称须为单个路径组成部分")
        base = RUNS_DIR if base_dir is None else Path(base_dir).resolve()
        base.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                base.mkdir()
            except FileExistsError:
                pass
            try:
                run_dir = Path(mkdtemp(prefix=f"{name}-", dir=base))
                break
            except FileNotFoundError:
                # Another successful run can remove the empty default parent.
                if base_dir is not None or base.is_file():
                    raise
    try:
        yield run_dir
    except BaseException:
        print(f"测试失败，保留现场：{run_dir}", file=sys.stderr, flush=True)
        raise
    else:
        if keep or os.environ.get("MODELLEDGER_KEEP_TEMP") == "1":
            print(f"按设置保留测试目录：{run_dir}", file=sys.stderr, flush=True)
        elif output_dir is None:
            release_rhino_active_doc(rhino_port, run_dir)
            try:
                shutil.rmtree(run_dir, onexc=_force_remove)
            except OSError:
                print(f"测试目录清理失败：{run_dir}", file=sys.stderr, flush=True)
                raise
            if base_dir is None:
                try:
                    base.rmdir()
                except OSError:
                    pass  # Other runs may still need the parent directory.
