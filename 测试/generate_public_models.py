"""Build public synthetic 3DM fixtures with rhino3dm==8.17.0 (generator-only).

Usage: python 测试/generate_public_models.py EMPTY_OUTPUT_DIRECTORY
Each family starts from one generated model to preserve IDs across its versions.
"""
import argparse
import base64
import hashlib
from pathlib import Path
import struct
from uuid import NAMESPACE_URL, uuid5
import zlib

import rhino3dm as r


def stable(family, name):
    return uuid5(NAMESPACE_URL, f"urn:modelledger:fixture:{family}:{name}")


def box(x, y, z, width, depth, height):
    return r.Brep.CreateFromBoundingBox(r.BoundingBox(
        r.Point3d(x, y, z), r.Point3d(x + width, y + depth, z + height)))


def attrs(family, name, layer):
    obj = r.ObjectAttributes()
    obj.Id = stable(family, name)
    obj.Name = name
    obj.LayerIndex = layer
    return obj


def make_base(family):
    model = r.File3dm()
    model.ApplicationName = "ModelLedger synthetic fixtures"
    model.Settings.ModelUnitSystem = r.UnitSystem.Millimeters
    model.Settings.ModelAbsoluteTolerance = 0.001
    indexes = {}
    names = ("入口", "立面") if family == 1 else ("Default", "入口", "立面")
    for name in names:
        layer = r.Layer()
        layer.Name = name
        layer.Id = stable(family, name)
        layer.Color = {"入口": (70, 130, 180, 255), "立面": (205, 92, 92, 255),
                       "Default": (0, 0, 0, 255)}[name]
        indexes[name] = model.Layers.Add(layer)
    entry, facade = indexes["入口"], indexes["立面"]

    def add(name, layer, geometry):
        assert model.Objects.AddBrep(geometry, attrs(family, name, layer)) == stable(family, name)

    add("Entry_Left_Jamb", entry, box(-200, -200, 0, 200, 200, 3000))
    add("Entry_Right_Jamb", entry, box(2400, -200, 0, 200, 200, 3000))
    if family == 1:
        for label, x in (("A", 0), ("B", 1800), ("C", 3600)):
            add("Facade_Panel_" + label, facade, box(x, 0, 3600, 1000, 180, 1000))
        return model
    add("Facade_Panel" if family == 2 else "Facade_Panel_B", facade,
        box(1800, 0, 3600, 1000, 180, 1000))

    def define(name, member, layer, geometry):
        index = model.InstanceDefinitions.Add(name, "", "", "", r.Point3d(0, 0, 0),
            (geometry,), (attrs(family, member, layer),))
        assert index >= 0
        return model.InstanceDefinitions.FindIndex(index).Id

    def place(def_id, name, layer, x, z):
        ref = r.InstanceReference(def_id, r.Transform.Translation(x, 0, z))
        assert model.Objects.AddInstanceObject(ref, attrs(family, name, layer)) == stable(family, name)

    shared = define("Shared_Bracket", "Bracket_Body", indexes["Default"], box(0, 0, 0, 200, 200, 200))
    place(shared, "Entry_Bracket_1", entry, 500, 2800)
    place(shared, "Facade_Bracket_1", facade, 2300, 3900)
    if family == 2:
        fin = define("Facade_Only_Fin", "Fin_Body", entry, box(0, 0, 0, 120, 80, 500))
        place(fin, "Facade_Fin_1", facade, 3100, 3900)
    return model


def encoded(model):
    options = r.File3dmWriteOptions()
    options.Version = 8
    options.SaveUserData = False
    return base64.b64decode(model.Encode(options))


def rewrite_field(data, chunk_type, old, new, count):
    # openNURBS v8 chunks have a four-byte type, eight-byte payload size and
    # CRC32 over this leaf's data. Only touch an exact validated leaf. Keeping
    # its size fixed preserves ancestor sizes; ancestor CRCs exclude subchunks.
    header = struct.pack("<I", chunk_type)
    start = 0
    candidates = []
    while (offset := data.find(header, start)) >= 0:
        start = offset + 1
        if offset + 16 > len(data):
            continue
        size = struct.unpack_from("<Q", data, offset + 4)[0]
        end = offset + 12 + size
        if size < 4 or end > len(data):
            continue
        body = data[offset + 12:end - 4]
        if body.count(old) == count and zlib.crc32(body) == struct.unpack_from("<I", data, end - 4)[0]:
            candidates.append((offset + 12, end, body))
    if len(candidates) != 1 or len(old) != len(new):
        raise ValueError("Unexpected fixture archive layout; refusing field rewrite")
    first, end, original = candidates[0]
    updated = original.replace(old, new)
    return data[:first] + updated + struct.pack("<I", zlib.crc32(updated)) + data[end:]


def export(model, path, rename=False):
    data = encoded(model)
    original = r.File3dm.FromByteArray(data)
    # openNURBS fills the revision author from the OS even on a fresh model.
    creator = original.CreatedBy
    if creator:
        if original.LastEditedBy != creator:
            raise ValueError("Unexpected authors in a newly generated fixture")
        alias = ("FixtureAuthor" * len(creator))[:len(creator)]
        old = creator.encode("utf-16-le") + b"\0\0"
        new = alias.encode("utf-16-le") + b"\0\0"
        data = rewrite_field(data, 0x20008021, old, new, 2)
    if rename:
        # The 8.17 Python binding exposes InstanceDefinition.Name as read-only.
        # An equal-length synthetic rename preserves its model-component UUID.
        data = rewrite_field(data, 0x40008002, "Shared_Bracket".encode("utf-16-le"),
                             "Shared_Renamed".encode("utf-16-le"), 1)
    check = r.File3dm.FromByteArray(data)
    assert check and not check.EmbeddedFilePaths()
    if creator:
        assert check.CreatedBy == check.LastEditedBy == alias
    if rename:
        assert check.InstanceDefinitions.FindIndex(0).Name == "Shared_Renamed"
    path.write_bytes(data)


def move(model, name, dx, dz):
    obj = next(obj for obj in model.Objects if obj.Attributes.Name == name)
    if not obj.Geometry.Translate(r.Vector3d(dx, 0, dz)):
        raise ValueError(name)


def generate(output):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Choose an empty output directory")
    for family, directory in enumerate(("exp01_local_layer_restore", "exp02_shared_block",
                                        "exp03_interleaved_checkin"), 1):
        folder = output / directory
        folder.mkdir()
        model = make_base(family)
        export(model, folder / "V1.3dm")
        if family == 1:
            move(model, "Entry_Right_Jamb", 1600, 0)
            move(model, "Facade_Panel_B", 350, 600)
            export(model, folder / "V2.3dm")
            model.Layers.FindIndex(1).Name = "立面_改名测试"
            export(model, folder / "V2_renamed.3dm")
        elif family == 2:
            move(model, "Entry_Right_Jamb", 1600, 0)
            edited = r.File3dm.FromByteArray(encoded(model))
            body = next(obj for obj in edited.Objects if obj.Attributes.Name == "Bracket_Body")
            scale = r.Transform.Scale(r.Plane.WorldXY(), 2.25, 1, 1)
            assert body.Geometry.Transform(scale)
            export(edited, folder / "V2_shared_def_edit.3dm")
            move(model, "Facade_Bracket_1", 350, 600)
            export(model, folder / "V2_instance_move.3dm")
            export(model, folder / "V2_def_renamed.3dm", rename=True)
        else:
            digest = hashlib.sha256((folder / "V1.3dm").read_bytes()).hexdigest()
            (folder / "V1.sha256").write_text(f"{digest}  V1.3dm\n", encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    generate(parser.parse_args().output)
