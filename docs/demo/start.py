"""Open an isolated, disposable workspace built from exactly two public 3DM fixtures."""
from pathlib import Path
import json
import shutil
import argparse
import sys
from tempfile import mkdtemp
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ledger_core import Container, Ledger, sha256
from rhino_preview import write_svg
from workspace_store import WorkspaceStore


class PublicSamples:
    """Only the two previously captured public files have offline preview data."""

    def __init__(self):
        self.summaries = {}
        for version in ("v1", "v2"):
            data = json.loads((HERE / f"{version}.json").read_text(encoding="utf-8"))
            self.summaries[data["sha256"]] = data

    def containers(self, snapshot):
        data = self.summaries[sha256(snapshot)]
        return [Container(row["id"], row["name"], row["full_path"]) for row in data["layers"]]

    def preview(self, ledger, version):
        data = self.summaries[version["sha256"]]
        key = version["version_id"]
        if data["preview_file"] != f"{key}.svg":
            raise ValueError("样例与预览版本不匹配")
        palette = {row["id"]: i for i, row in enumerate(data["layers"])}
        boxes = [[palette[obj["layer_id"]], *obj["bbox_min"], *obj["bbox_max"]] for obj in data["objects"]]
        write_svg(ledger.root / "previews" / f"{key}.svg", data["bounds"], boxes)
        shutil.copyfile(HERE / f"{key}.json", ledger.root / "meta" / f"{key}.json")


def prepare():
    samples = PublicSamples()
    source = ROOT / "数据/public/exp01_local_layer_restore"
    files = [source / "V1.3dm", source / "V2_renamed.3dm"]
    if {sha256(path) for path in files} != set(samples.summaries):
        raise ValueError("公开样例已变化，请使用与演示配套的源码和样例")
    parent = ROOT / "temp"
    parent.mkdir(exist_ok=True)
    folder = Path(mkdtemp(prefix="modelledger-demo-", dir=parent))
    store = WorkspaceStore(folder)
    store.init_workspace("ModelLedger 公开样例")
    relative = "模型/入口与立面.3dm"
    path = folder / relative
    mid = "m_" + uuid4().hex
    ledger = Ledger(store._ledger(mid).root, samples, storage="local")
    shutil.copyfile(files[0], path)
    first = ledger.init(path, "设计师 A", "登记公开样例基线", name=path.name)
    for name in ("meta", "previews", "staged"):
        (ledger.root / name).mkdir(exist_ok=True)
    samples.preview(ledger, first)
    shutil.copyfile(files[1], path)
    second = ledger.record(path, "设计师 A", "demo-v2", "调整入口门柱和立面板")["version"]
    samples.preview(ledger, second)
    with store._locked() as project:
        project["models"][mid] = dict(model_id=mid, rel_path=relative)
        store._save(project)
    return folder


if __name__ == "__main__":
    from modelledger_ui import main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="只打印本地地址，不自动打开浏览器")
    args = parser.parse_args()
    folder = prepare()
    print(f"独立演示项目位于 {folder}，按 Ctrl+C 停止服务。", flush=True)
    sys.argv = [sys.argv[0], "--port", "0", "--workspace", str(folder),
                "--state-file", str(folder.parent / (folder.name + ".json"))]
    if args.no_browser:
        sys.argv.append("--no-browser")
    main()
