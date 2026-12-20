"""Rhino implementation of the local ledger adapter."""

import os
from pathlib import Path

if __package__:
    from .ledger_core import Comparison, Container, Impact
    from .rhino_host import interactive_source, run
    from .rhino_preview import open_in_rhino, publish_version_cache, workbench_source
else:
    from ledger_core import Comparison, Container, Impact
    from rhino_host import interactive_source, run
    from rhino_preview import open_in_rhino, publish_version_cache, workbench_source


LAYER_STRUCTURE_ID = "layer_structure"


class RhinoAdapter:
    def __init__(self, port=10500, *, defer_dense_index=False):
        folder = Path(__file__).parent
        self.port = port
        self.defer_dense_index = defer_dense_index
        file3dm = (folder / "rhino_file3dm.py").read_text(encoding="utf-8")
        ledger_host = (folder / "rhino_ledger_host.py").read_text(encoding="utf-8")
        self.source = file3dm + "\n" + ledger_host
        self.workbench_source = workbench_source(file3dm, ledger_host)

    def _call(self, action, **values):
        request = {"action": action, **{key: str(value) if isinstance(value, Path) else value
                                        for key, value in values.items()}}
        return run(self.port, self.source, request)

    def containers(self, snapshot):
        return [Container(**row) for row in self._call("containers", snapshot=snapshot)]

    def logical_resources(self, snapshot):
        return [Container(LAYER_STRUCTURE_ID, "图层结构", "图层结构")]

    @property
    def interactive_source(self):
        return interactive_source(self.workbench_source)

    def workbench(self, action, *, timeout=120, interactive=False, **values):
        request = {"action": action, **{key: str(value) for key, value in values.items()}}
        source = self.interactive_source if interactive and action in ("layers", "diff") else self.workbench_source
        return run(self.port, source, request, timeout=timeout)

    def capture_version_cache(self, snapshot_path, preview_png_path):
        options = {"mesh_vertex_limit": 100000} if self.defer_dense_index else {}
        return self.workbench("cache", snapshot=snapshot_path, png=preview_png_path, **options)

    def version_cache(self, root, snapshot, record):
        return publish_version_cache(root, snapshot, record, self.capture_version_cache)

    def prepare_promotion(self, snapshot, cache, checkpoint):
        if type(self).prepare_version is not RhinoAdapter.prepare_version:
            return self.prepare_version(snapshot, cache)
        return self.prepare_version(snapshot, cache, checkpoint=checkpoint)

    def prepare_version(self, snapshot, cache, *, checkpoint=None):
        """Only combine the built-in checks. Custom hooks retain their own semantics."""
        if (cache != self.version_cache or getattr(cache, "__func__", None) is not RhinoAdapter.version_cache
                or type(self).containers is not RhinoAdapter.containers):
            return None
        # The ledger owns a unique staging directory for this candidate.
        png = snapshot.parent / "capture.png"
        captured = self.capture_version_cache(snapshot, png)
        summary = captured["summary"]
        layers = summary["layers"]
        if not isinstance(layers, list) or len(layers) != summary["layer_count"]:
            raise ValueError("Rhino 返回的图层清单不完整")
        rows = [Container(row["id"], row["name"], row["full_path"]) for row in layers]

        def reuse(path, destination):
            if path != snapshot or png.is_symlink():
                raise ValueError("预览暂存路径无效")
            if png.is_file():
                png.rename(destination)
            return captured

        def publish(root, candidate, record):
            return publish_version_cache(root, candidate, record, reuse, checkpoint=checkpoint)

        return rows, publish

    def open_in_rhino(self, path):
        return open_in_rhino(self.port, path)

    def inspect(self, baseline, work):
        return Impact(**self._call("inspect", baseline=baseline, work=work))

    def compare(self, baseline, work, head, container_id):
        return Comparison(**self._call("compare", baseline=baseline, work=work, head=head,
                                       container_id=container_id))

    def apply(self, work, head, container_id, output):
        self._write("apply", output, work=work, head=head, container_id=container_id)

    def compare_scope(self, baseline, work, head, scope):
        return Comparison(**self._call("compare_scope", baseline=baseline, work=work, head=head, scope=scope))

    def apply_scope(self, work, head, scope, output):
        self._write("apply_scope", output, work=work, head=head, scope=scope)

    def _write(self, action, output, **values):
        if os.path.lexists(output):
            raise FileExistsError(f"候选输出必须尚不存在 {output}")
        try:
            self._call(action, output=output, **values)
        except Exception:
            output.unlink(missing_ok=True)
            raise
