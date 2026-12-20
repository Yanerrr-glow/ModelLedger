"""Compare stored Rhino layer evidence without resolving or opening snapshots."""

if __package__:
    from .rhino_layer_fingerprint import SHARED_CATEGORIES
else:
    from rhino_layer_fingerprint import SHARED_CATEGORIES


LAYER_FIELDS = ("name", "full_path", "parent_layer_id", "object_count")
CACHE_LIMIT = "预览缓存仅记录图层和顶层对象摘要，无法核实完整的几何、属性及共享资源"


def _layer_view(key, row):
    return {"id": key, **{name: row.get(name) for name in LAYER_FIELDS}}


def _layer_changes(before, after):
    return [status for field, status in (("name", "renamed"), ("parent_layer_id", "moved"))
            if before.get(field) is not None and after.get(field) is not None
            and before[field] != after[field]]


def _sorted_rows(rows):
    return sorted(rows, key=lambda row: ((row["new"] or row["old"])["full_path"] or "", row["id"]))


def compare_layer_indexes(old, new):
    before, after = old["layers"], new["layers"]
    rows = []
    for key in before.keys() | after.keys():
        a, b = before.get(key), after.get(key)
        if a is None or b is None:
            states = ["added" if a is None else "deleted"]
        else:
            states = _layer_changes(a, b)
            identity_changed = bool(states)
            if a["content"] != b["content"] or a["object_count"] != b["object_count"]:
                states.append("content_modified")
            if (a["properties"] != b["properties"]
                    or (not identity_changed and a["attributes"] != b["attributes"])):
                states.append("attributes_modified")
        rows.append({"id": key, "old": _layer_view(key, a) if a is not None else None,
                     "new": _layer_view(key, b) if b is not None else None,
                     "states": states or ["unchanged"]})
    shared = {key: "changed" if old["shared"][key] != new["shared"][key] else "unchanged"
              for key in SHARED_CATEGORIES}
    return {"source": "index", "layers": _sorted_rows(rows), "shared": shared}


def _cache_layers(cache):
    if cache is None:
        return None
    rows = cache["layers"]
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows):
        return None
    layers = {row["id"]: row for row in rows}
    return layers if len(layers) == len(rows) else None


def _object_evidence(cache):
    if cache is None or not isinstance(cache.get("objects"), list):
        return None
    groups = {}
    for row in cache["objects"]:
        if not isinstance(row, dict) or not all(isinstance(row.get(field), str) for field in ("layer_id", "id")):
            return None
        groups.setdefault(row["layer_id"], {})[row["id"]] = (
            row.get("bbox_min"), row.get("bbox_max"), row.get("color"))
    return groups


def _objects_changed(key, before, after):
    if before is None or after is None:
        return False
    a, b = before.get(key, {}), after.get(key, {})
    return a.keys() != b.keys() or any(
        x is not None and y is not None and x != y
        for obj_id in a for x, y in zip(a[obj_id], b[obj_id])
    )


def compare_layer_caches(old, new, old_index=None, new_index=None):
    # An available index proves layer membership even if its old preview cache was lost.
    old_layers, new_layers = _cache_layers(old), _cache_layers(new)
    before = old_layers if old_layers is not None else (old_index or {}).get("layers")
    after = new_layers if new_layers is not None else (new_index or {}).get("layers")
    known_before, known_after = before is not None, after is not None
    before, after = before or {}, after or {}
    objects_before, objects_after = _object_evidence(old), _object_evidence(new)
    rows = []
    for key in before.keys() | after.keys():
        a, b = before.get(key), after.get(key)
        if a is None and known_before:
            states = ["added"]
        elif b is None and known_after:
            states = ["deleted"]
        else:
            states = []
            if a is not None and b is not None:
                states = _layer_changes(a, b)
                # Legacy rows can omit name. The last path component identifies the layer name.
                if (not a.get("name") or not b.get("name")) and a.get("full_path") and b.get("full_path"):
                    if a["full_path"].split("::")[-1] != b["full_path"].split("::")[-1]:
                        states.append("renamed")
                counts = a.get("object_count"), b.get("object_count")
                if (old_layers is not None and new_layers is not None and None not in counts and counts[0] != counts[1]
                        or _objects_changed(key, objects_before, objects_after)):
                    states.append("content_modified")
            states.append("unverified")
        row = {"id": key, "old": _layer_view(key, a) if a is not None else None,
               "new": _layer_view(key, b) if b is not None else None, "states": states}
        if "unverified" in states:
            row["reason"] = CACHE_LIMIT if known_before and known_after else "至少一个版本缺少图层清单"
        rows.append(row)
    return {"source": "cache", "layers": _sorted_rows(rows),
            "shared": {key: "unverified" for key in SHARED_CATEGORIES},
            "missing_layer_data": not (known_before and known_after)}
