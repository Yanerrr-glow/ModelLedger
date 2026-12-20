"""Cache version summaries and local previews next to the ledger."""

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import socket
import time
from uuid import uuid4

if __package__:
    from .ledger_core import sha256
    from .modelledger_paths import state_directory
    from .rhino_host import RhinoConnectionError, run
    from .rhino_layer_fingerprint import LAYER_INDEX_ALGORITHM, SHARED_CATEGORIES
else:
    from ledger_core import sha256
    from modelledger_paths import state_directory
    from rhino_host import RhinoConnectionError, run
    from rhino_layer_fingerprint import LAYER_INDEX_ALGORITHM, SHARED_CATEGORIES


VERSION_ID = re.compile(r"v[1-9][0-9]*(?:\.[1-9][0-9]*)?\Z")
PALETTE = ("#2563eb", "#0f766e", "#9a3412", "#525fad", "#a16207", "#466579")
HOST_FOLDER = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
FINGERPRINT_SOURCE = (HOST_FOLDER / "rhino_layer_fingerprint.py").read_text(encoding="utf-8")
HEALTH_SOURCE = """
import Rhino

def run_request(request):
    doc = Rhino.RhinoDoc.ActiveDoc
    return {"version": str(Rhino.RhinoApp.Version), "active_document": (doc.Path or None) if doc else None,
            "modified": bool(doc and doc.Modified)}
"""


class RhinoOpenError(ValueError):
    pass


def workbench_source(file3dm, ledger_host):
    host = (HOST_FOLDER / "rhino_workbench_host.py").read_text(encoding="utf-8")
    return f"{file3dm}\nfile3dm_request = run_request\n{ledger_host}\n{FINGERPRINT_SOURCE}\n{host}"


def run_workbench(port, action, *, timeout=120, **values):
    source = workbench_source((HOST_FOLDER / "rhino_file3dm.py").read_text(encoding="utf-8"),
                              (HOST_FOLDER / "rhino_ledger_host.py").read_text(encoding="utf-8"))
    request = {"action": action, **{key: str(value) for key, value in values.items()}}
    return run(port, source, request, timeout=timeout)


def probe_rhino(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.4):
            pass
    except OSError:
        return {"online": False}
    try:
        return {"online": True, **run(port, HEALTH_SOURCE, {"action": "health"}, timeout=2)}
    except (RuntimeError, ValueError, TypeError, AttributeError):
        # The port is open, but Rhino is still starting or busy with another task.
        return {"online": False, "listening": True}


def open_in_rhino(port, path):
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() != ".3dm" or not path.is_file():
        raise ValueError("请选择有效的 .3dm 模型文件")
    health = probe_rhino(port)
    if not health["online"]:
        raise RhinoConnectionError("Rhino 未连接")
    if health["modified"]:
        raise RhinoOpenError("Rhino 当前文档有未保存修改，请先保存后再打开其他版本")
    temp = state_directory()
    temp.mkdir(parents=True, exist_ok=True)
    # A successful document switch may close the original RhinoAI connection.
    # The Idle callback checks Modified again and reports to a local file.
    folder = temp / f"rhino-open-{uuid4().hex}"
    # Inherit the workspace ACL so Rhino and the service can both use the reply.
    folder.mkdir()
    reply = folder / "result.json"
    try:
        deadline = time.time() + 12
        try:
            run_workbench(port, "open", path=path, reply=reply, deadline=deadline, timeout=5)
        except RhinoConnectionError as exc:
            if "10054" not in str(exc) and "closed connection" not in str(exc) and "timed out" not in str(exc):
                raise
        until = time.monotonic() + 40
        while not reply.is_file() and time.monotonic() < until:
            time.sleep(.05)
        if not reply.is_file():
            raise RhinoOpenError("Rhino 尚未确认打开文件，请检查 Rhino 是否正在等待操作")
        result = json.loads(reply.read_text(encoding="utf-8"))
    finally:
        reply.unlink(missing_ok=True)
        reply.with_suffix(".pending").unlink(missing_ok=True)
        folder.rmdir()
    if "error" in result:
        raise RhinoOpenError(result["error"])
    # For a second or two after a document switch, requests can come back empty and look
    # offline, even after one good reply. Wait for several in a row, so a caller opening
    # another file next is not refused.
    until = time.monotonic() + 8
    steady = 0
    while steady < 4 and time.monotonic() < until:
        steady = steady + 1 if probe_rhino(port)["online"] else 0
        time.sleep(.15)
    return result


def cache_path(root, directory, name):
    parent = root / directory
    path = parent / name
    if (parent.resolve() != parent or path.parent != parent or path.resolve() != path
            or parent.is_symlink() or path.is_symlink()):
        raise ValueError("预览缓存路径无效")
    return path


def read_version_cache(root, version, *, require_preview=True):
    vid = version["version_id"]
    if not VERSION_ID.fullmatch(vid):
        return None
    try:
        path = cache_path(root, "meta", f"{vid}.json")
        summary = json.loads(path.read_text(encoding="utf-8"))
        name = summary.get("preview_file", summary.get("preview"))
        if summary["sha256"] == version["sha256"] and isinstance(summary["layers"], list):
            preview = name in (f"{vid}.png", f"{vid}.svg") and cache_path(root, "previews", name).is_file()
            if require_preview and not preview:
                return None
            summary.setdefault("layer_count", len(summary["layers"]))
            summary.setdefault("block_definition_count", summary.get("block_count"))
            summary["preview_file"] = name if preview else None
            summary["preview_kind"] = Path(name).suffix[1:] if preview else None
            return summary
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _index_path(root, version):
    vid = version["version_id"]
    if not VERSION_ID.fullmatch(vid):
        raise ValueError("版本号无效")
    return cache_path(root, "meta", f"{vid}.index.json")


def _valid_index(index, version):
    return (index["sha256"] == version["sha256"]
            and type(index["algorithm"]) is int and index["algorithm"] == LAYER_INDEX_ALGORITHM
            and all(isinstance(index["shared"][key], str) for key in SHARED_CATEGORIES)
            and all(
                isinstance(key, str)
                and type(row["object_count"]) is int and row["object_count"] >= 0
                and all(isinstance(row[field], str) for field in
                        ("name", "full_path", "parent_layer_id", "attributes", "properties", "content"))
                for key, row in index["layers"].items()))


def read_layer_index(root, version):
    try:
        index = json.loads(_index_path(root, version).read_text(encoding="utf-8"))
        if _valid_index(index, version):
            return index
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _promotion_index(root, version, checkpoint, summary):
    if (not checkpoint or checkpoint.get("kind") != "checkpoint" or checkpoint.get("expired")
            or checkpoint["version_id"] != version.get("parent_id") or checkpoint["sha256"] != version["sha256"]):
        return None
    index = read_layer_index(root, checkpoint)
    if index is None:
        return None
    rows = index["layers"]
    layers = summary["layers"]
    total_objects = summary.get("file_object_count")
    if total_objects is not None and sum(row["object_count"] for row in rows.values()) != total_objects:
        return None
    if set(rows) != {row["id"] for row in layers}:
        return None
    fields = ("name", "full_path", "parent_layer_id")
    if any(rows[row["id"]][field] != row.get(field) for row in layers for field in fields):
        return None
    return index


def _stage_index(path, index, version):
    payload = {"sha256": version["sha256"],
               **{key: index[key] for key in ("algorithm", "layers", "shared")}}
    if not _valid_index(payload, version):
        raise ValueError("Rhino 返回了无效的图层索引")
    path.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def _publish_file(source, target):
    with source.open("rb+") as stream:
        os.fsync(stream.fileno())
    os.replace(source, target)


def rebuild_layer_index(root, snapshot, version, capture):
    index_path = _index_path(root, version)
    index_path.parent.mkdir(exist_ok=True)
    stage = root / f"cache-{uuid4().hex}"
    stage.mkdir()
    staged_index = stage / "index.json"
    try:
        _stage_index(staged_index, capture(snapshot), version)
        if sha256(snapshot) != version["sha256"]:
            raise ValueError("补建索引期间快照内容发生变化")
        _publish_file(staged_index, index_path)
    finally:
        staged_index.unlink(missing_ok=True)
        stage.rmdir()


def write_svg(path, bounds, boxes):
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="720" height="320" viewBox="0 0 720 320">',
             '<rect width="720" height="320" fill="#f8fafc"/>',
             '<g font-family="sans-serif" fill="#475569" font-size="14">']
    for offset, axis, label in ((20, 1, "俯视 · X / Y"), (370, 2, "正视 · X / Z")):
        parts.append(f'<rect x="{offset}" y="20" width="330" height="280" rx="8" '
                     'fill="#fff" stroke="#dbe4ee"/>')
        for x in range(20, 330, 24):
            parts.append(f'<path d="M{offset+x} 58v222" stroke="#e9eff5"/>')
        for y in range(58, 281, 24):
            parts.append(f'<path d="M{offset+20} {y}h288" stroke="#e9eff5"/>')
        parts.append(f'<text x="{offset+16}" y="44">{label}</text>')
        if bounds is None:
            parts.append(f'<text x="{offset+165}" y="170" text-anchor="middle">无可绘制的模型边界</text>')
            continue
        # Normalize first so unusually large coordinate ranges stay drawable.
        magnitude = max(1, *(abs(value) for value in bounds))
        x0, y0 = bounds[0] / magnitude, bounds[axis] / magnitude
        width = bounds[3] / magnitude - x0
        height = bounds[axis + 3] / magnitude - y0
        scale = 1 / max(width / 268, height / 188, 1e-300)
        cx = offset + (330 - width * scale) / 2
        cy = 169 + height * scale / 2
        for color, *box in boxes or [[0, *bounds]]:
            x = cx + (box[0] / magnitude - x0) * scale
            y = cy - (box[axis+3] / magnitude - y0) * scale
            w = max(1.8, (box[3] / magnitude - box[0] / magnitude) * scale)
            h = max(1.8, (box[axis+3] / magnitude - box[axis] / magnitude) * scale)
            fill = PALETTE[color]
            parts.append(f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" '
                         f'fill="{fill}" fill-opacity=".13" stroke="{fill}" stroke-width="1.35"/>')
    parts.extend(("</g>", "</svg>"))
    path.write_text("\n".join(parts), encoding="utf-8")


@contextmanager
def publish_version_cache(root, snapshot, version, capture, *, checkpoint=None):
    """Publish derived files before the ledger exposes their version."""
    vid = version["version_id"]
    if not VERSION_ID.fullmatch(vid):
        raise ValueError("版本号无效")
    meta = cache_path(root, "meta", f"{vid}.json")
    png = cache_path(root, "previews", f"{vid}.png")
    svg = cache_path(root, "previews", f"{vid}.svg")
    meta.parent.mkdir(exist_ok=True)
    png.parent.mkdir(exist_ok=True)
    stage = root / f"cache-{uuid4().hex}"
    stage.mkdir()
    staged_png = stage / "preview.png"
    staged_svg = stage / "preview.svg"
    staged_meta = stage / "summary.json"
    staged_index = stage / "index.json"
    published = []
    try:
        captured = capture(snapshot, staged_png)
        summary = captured["summary"]
        image, staged_image = png, staged_png
        if not staged_png.is_file():
            palette = {row["id"]: index % len(PALETTE) for index, row in enumerate(summary["layers"])}
            boxes = [[palette[row["layer_id"]], *row["bbox_min"], *row["bbox_max"]]
                     for row in summary["objects"] if row["bbox_min"] is not None]
            write_svg(staged_svg, summary["bounds"], boxes)
            image, staged_image = svg, staged_svg
        if sha256(snapshot) != version["sha256"]:
            raise ValueError("生成预览期间快照内容发生变化")
        inherited = _promotion_index(root, version, checkpoint, summary)
        if inherited is not None:
            captured = {**captured, "index": inherited}
            summary.pop("layer_index_error", None)
            summary.pop("layer_index_deferred", None)
        if not summary.get("layer_index_error") and not summary.get("layer_index_deferred"):
            try:
                index = _index_path(root, version)
                _stage_index(staged_index, captured["index"], version)
                _publish_file(staged_index, index)
                published.append(index)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
                summary["layer_index_error"] = f"{type(exc).__name__}: {exc}"
        if summary.get("layer_index_error"):
            LOGGER.warning("已跳过 %s 的 %s 图层索引：%s", root, vid, summary["layer_index_error"])
        summary.update({"preview_file": image.name, "preview_kind": image.suffix[1:],
                        "sha256": version["sha256"]})
        staged_meta.write_text(json.dumps(summary, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        for source, target in ((staged_image, image), (staged_meta, meta)):
            _publish_file(source, target)
            published.append(target)
        yield
    except Exception:
        # Preserve the cache if an exception occurred after replacing state.json.
        try:
            state = json.loads((root / "state.json").read_text(encoding="utf-8"))
            committed = state["versions"].get(vid, {}).get("sha256") == version["sha256"]
        except FileNotFoundError:
            committed = False
        except (OSError, ValueError, TypeError, KeyError):
            committed = True
        if not committed:
            for path in reversed(published):
                path.unlink(missing_ok=True)
        raise
    finally:
        for path in (staged_png, staged_svg, staged_meta, staged_index):
            path.unlink(missing_ok=True)
        stage.rmdir()


def capture_version_cache(port, snapshot_path, repo_root, version_id):
    snapshot = Path(snapshot_path).resolve(strict=True)
    root = Path(repo_root).resolve()
    version = {"version_id": version_id, "sha256": sha256(snapshot)}
    if VERSION_ID.fullmatch(version_id) and cache_path(root, "meta", f"{version_id}.json").is_file():
        return read_version_cache(root, version)

    def capture(path, png):
        return run_workbench(port, "cache", snapshot=path, png=png)

    with publish_version_cache(root, snapshot, version, capture):
        return read_version_cache(root, version)
