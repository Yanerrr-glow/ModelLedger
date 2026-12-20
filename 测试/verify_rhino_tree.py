"""Use only a dedicated, clean Rhino instance and disposable model copies."""
from pathlib import Path
import os
import shutil
import sys
from time import perf_counter, sleep
from uuid import uuid4
from verify_workspace import SAMPLES, FIXTURES, run, serve
from test_temp import managed_temp_dir
from rhino_preview import probe_rhino, open_in_rhino
from rhino_recovery import Recovery, set_recovery_enabled


def verify(port, output):
    assert port != 10500 and probe_rhino(port)["modified"] is False
    os.environ["MODELLEDGER_STATE_DIR"] = str(output / "state")
    root = output / "workspace"
    rel = "模型/分支验收.3dm"
    work = root / rel
    with serve(output, "tree", port, root) as c:
        c.mutate("init", name="版本树验收")
        shutil.copyfile(SAMPLES / "V1.3dm", work)
        mid = c.model("track", rel, owner="tester", message="起点")["model_id"]

        def action(name, **args):
            return c.mutate("model/history", rel_path=rel, action=name, **args)

        action("settings", enabled=False)
        shutil.copyfile(SAMPLES / "V2_instance_move.3dm", work)
        c.model("record", rel, message="东侧入口", owner="tester")
        shutil.copyfile(SAMPLES / "V2_def_renamed.3dm", work)
        open_in_rhino(port, work)
        assert Path(probe_rhino(port)["active_document"]) == work
        try:
            run(port, FIXTURES, dict(action="mark_document", path=str(work), modified=True))
            action("switch", version="v1", expected=409)
            assert c.detail(rel)["status"]["head"] == "v2"
        finally:
            run(port, FIXTURES, dict(action="mark_document", path=str(work), modified=False))
        switched = action("switch", version="v1")["detail"]["status"]
        assert switched["head"] == "v1" and switched["versions"][-1]["source"] == "switch-backup"
        assert Path(probe_rhino(port)["active_document"]) == work
        assert work.read_bytes() == (SAMPLES / "V1.3dm").read_bytes()
        print("PASS clean switch, unsaved guard, backup, reopen", flush=True)
        set_recovery_enabled(True)
        recorder = Recovery(root, port, "tester", "test-session")
        for i in range(2):
            def invoke():
                return run(port, """
def run_request(req):
    import Rhino
    doc = Rhino.RhinoDoc.ActiveDoc
    if doc.Path != req['path']:
        raise ValueError(doc.Path)
    point = Rhino.Geometry.Point3d(req['i'], 100, 10)
    return {'result': {'point': str(doc.Objects.AddPoint(point))}}
""", {"path": str(work), "i": i})
            start = perf_counter()
            recorder.edit("run_python", uuid4().hex, invoke)
            versions = c.detail(rel)["status"]["versions"]
            print("agent", i, len(versions), perf_counter() - start, flush=True)
            assert len(versions) == 5 + i
            assert versions[-1]["kind"] == "checkpoint" and versions[-1]["has_layer_index"]
        head = versions[-1]["version_id"]
        assert not list((root / ".modelledger/recovery").glob("*.3dm"))
        assert c.read("model/layer-changes", model_id=mid, old="v1", new=head)["source"] == "index"
        assert action("preview", version=head)["detail"]["status"]["versions"][-1]["has_preview"]
        assert action("promote", version=head, message="西侧入口")["version"]["version_id"] == "v3"
        assert Path(probe_rhino(port)["active_document"]) == work
        run(port, FIXTURES, dict(action="mark_document", path=str(work), modified=False))
        assert recorder.status()["status"] == "recorded"
        print("PASS recovery, index reuse, preview, promote", root, flush=True)
        action("settings", enabled=True)
        for enabled in (True, False, True):
            action("settings", enabled=enabled)
            before = c.detail(rel)["status"]["head"]
            run(port, """
def run_request(req):
    import Rhino
    doc = Rhino.RhinoDoc.ActiveDoc
    if doc.Path != req['path']:
        raise ValueError(doc.Path)
    doc.Objects.AddPoint(Rhino.Geometry.Point3d(0, 0, req['z']))
    if not Rhino.RhinoApp.RunScript("_Save", False):
        raise ValueError("save failed")
    return True
""", {"path": str(work), "z": perf_counter() % 100})
            sleep(3.5)
            status = c.detail(rel)["status"]
            assert (status["head"] != before) == enabled, status["head"]
            assert status["versions"][-1]["source"] == "manual-save"
        print("PASS Rhino Save on/off/on", status["head"])


if __name__ == "__main__":
    with managed_temp_dir("rhino-tree", keep=True) as output:
        verify(int(sys.argv[1]), output)
