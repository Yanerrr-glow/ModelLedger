"""Executed inside Rhino. Never use Save or SaveAs for automatic recovery."""


def run_request(request):
    import os
    import Rhino

    if request.get("read_path"):
        return recovery_fingerprints(Rhino, request["read_path"], legacy=True)

    doc = __rhino_doc__
    identity = [os.getpid(), int(doc.RuntimeSerialNumber), doc.Path or ""]
    if not request:
        return identity
    if identity != request["doc"] or Rhino.RhinoDoc.ActiveDoc.RuntimeSerialNumber != doc.RuntimeSerialNumber:
        raise RuntimeError("Rhino document changed")
    path = request["path"]
    if os.path.exists(path):
        raise FileExistsError(path)
    modified = doc.Modified
    options = Rhino.FileIO.FileWriteOptions()
    options.UpdateDocumentPath = False
    options.SuppressDialogBoxes = True
    options.WriteSelectedObjectsOnly = False
    options.WriteUserData = True
    if not doc.Write3dmFile(path, options):
        raise RuntimeError("Write3dmFile failed")
    if doc.Modified != modified or (doc.Path or "") != identity[2]:
        raise RuntimeError("Snapshot changed document path or modified flag")
    return {**recovery_fingerprints(Rhino, path, legacy=request.get("legacy", False)), "modified": modified}


def recovery_fingerprints(Rhino, path, *, legacy):
    # File headers, thumbnails and revision dates vary even on consecutive writes.
    model = Rhino.FileIO.File3dm.Read(path)
    if model is None:
        raise RuntimeError("Unreadable recovery file")
    try:
        if legacy:
            return layer_fingerprints(model, legacy=True)
        try:
            result = layer_fingerprints(model, display=True)
            if "display" in result:
                try:
                    result["display"]["document"] = fingerprint_digest(document_state(model))
                except Exception:
                    # Unknown plug-in data cannot certify a presentation-only change.
                    result["display"]["document"] = None
            return result
        except Exception as exc:
            result = layer_fingerprints(model, legacy=True)
            return {**result, "layer_index_error": f"{type(exc).__name__}: {exc}"}
    finally:
        model.Dispose()
