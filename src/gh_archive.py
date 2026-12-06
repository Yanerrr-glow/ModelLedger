"""Offline GH_IO archive reader and lossless field editor for Grasshopper 1.

Rhino 8.36's writer uses raw DEFLATE for .gh and UTF-8 XML for .ghx.
GH_IO binary chunks store item and child counts, and item types determine their
payload length. Keep source spans so an edit never rewrites unrelated fields.
"""

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
import base64
import gzip
import hashlib
import math
from pathlib import Path
import re
import struct
from uuid import UUID, uuid4
from xml.parsers import expat
from xml.sax.saxutils import escape
import zlib


FORMATS = {".gh", ".ghx"}
TYPES = {
    "57da07bd-ecab-415d-9d86-af36d7073abc": "slider",
    "2e78987b-9dfb-42a2-8b76-3923ac8bd91a": "toggle",
    "59e0b89a-e487-49f8-bab8-b5bab16be14c": "panel",
    "00027467-0d24-4fa7-b178-8dc0ac5f42ec": "valuelist",
    "c552a431-af5b-46a9-a8a4-0fcbc27ef596": "group",
}
DEFAULT_NAMES = {
    "slider": {"number slider", "slider"}, "toggle": {"boolean toggle", "toggle"},
    "panel": {"panel"}, "valuelist": {"value list", "valuelist"},
}
ROUNDING = {0: "float", 1: "int", 2: "even", 3: "odd"}

# GH_IO.Types.GH_Types, verified against the installed library and its files.
FIXED = {
    1: "?", 2: "B", 3: "i", 4: "q", 5: "f", 6: "d", 7: "4I", 8: "q", 9: "16s",
    30: "2i", 31: "2f", 32: "2i", 33: "2f", 34: "4i", 35: "4f", 36: "I",
    50: "2d", 51: "3d", 52: "4d", 60: "2d", 61: "4d", 70: "6d", 71: "6d",
    72: "9d", 80: "3i",
}
XML_FIELDS = {
    30: "X Y", 31: "X Y", 32: "W H", 33: "W H", 34: "X Y W H", 35: "X Y W H",
    50: "X Y", 51: "X Y Z", 52: "X Y Z W", 60: "A B", 61: "Au Bu Av Bv",
    70: "Ax Ay Az Bx By Bz", 71: "Xmin Ymin Zmin Xmax Ymax Zmax",
    72: "Ox Oy Oz Xx Xy Xz Yx Yy Yz", 80: "Major Minor Revision",
}


class ArchiveError(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    code: int
    value: object
    start: int
    end: int
    empty_tag: str = ""


@dataclass
class Chunk:
    name: str
    index: int
    items: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def value(self, name, default=None):
        item = self.items.get((name, -1))
        return item.value if item is not None else default

    def child(self, name):
        return next((child for child in self.children if child.name == name), EMPTY)

    def indexed(self, name):
        return [item.value for (key, _), item in sorted(self.items.items()) if key == name]


EMPTY = Chunk("", -1)


def _dotnet_decimal(parts):
    low, mid, high, flags = parts
    scale = (flags >> 16) & 255
    magnitude = high << 64 | mid << 32 | low
    return Decimal((flags >> 31, tuple(map(int, str(magnitude))), -scale))


def _length_prefix(number):
    result = bytearray()
    while number >= 128:
        result.append((number & 127) | 128)
        number >>= 7
    result.append(number)
    return result


class BinaryReader:
    def __init__(self, data):
        self.data = data
        self.position = 0

    def take(self, size):
        start = self.position
        if not 0 <= size <= len(self.data) - start:
            raise ArchiveError("GH 二进制档案长度无效")
        self.position += size
        return self.data[start:self.position]

    def unpack(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))

    def integer(self):
        return self.unpack("i")[0]

    def string(self):
        size = 0
        for shift in range(0, 35, 7):
            part = self.take(1)[0]
            size |= (part & 127) << shift
            if part < 128:
                return self.take(size).decode("utf-8")
        raise ArchiveError("GH 二进制字符串长度无效")

    def value(self, code):
        if code == 10:
            return self.string()
        if code in (20, 21, 37):
            count = self.integer()
            if code == 21:
                return tuple(v for v, in struct.iter_unpack("<d", self.take(count * 8)))
            return self.take(count)
        if code not in FIXED:
            raise ArchiveError(f"GH 档案含无法定位结束位置的二进制类型 {code}")
        parts = self.unpack(FIXED[code])
        if code == 7:
            return _dotnet_decimal(parts)
        if code == 9:
            return str(UUID(bytes_le=parts[0]))
        if code == 36:
            return tuple((parts[0] >> shift) & 255 for shift in (24, 16, 8, 0))
        return parts[0] if len(parts) == 1 else parts

    def chunk(self):
        chunk = Chunk(self.string(), self.integer())
        items, children = self.unpack("2i")
        if min(items, children) < 0 or items + children > len(self.data) - self.position:
            raise ArchiveError("GH 档案块计数无效")
        for _ in range(items):
            key = self.string(), self.integer()
            code = self.integer()
            start = self.position
            value = self.value(code)
            chunk.items[key] = Item(code, value, start, self.position)
        chunk.children = [self.chunk() for _ in range(children)]
        return chunk


@dataclass
class XmlNode:
    tag: str
    attributes: dict
    start: int
    end: int = 0
    children: list = field(default_factory=list)
    text: list = field(default_factory=list)


def _xml_value(code, node):
    value = "".join(node.text)
    if code in XML_FIELDS:
        fields = {child.tag: "".join(child.text) for child in node.children}
        cast = int if code in (30, 32, 34, 80) else float
        return tuple(cast(fields[name]) for name in XML_FIELDS[code].split())
    if code == 36:
        return tuple(map(int, "".join(node.children[0].text).split(";")))
    if code in (20, 21, 37):
        payload = base64.b64decode("".join(node.children[0].text))
        return tuple(v for v, in struct.iter_unpack("<d", payload)) if code == 21 else payload
    if code == 1:
        return value.strip().lower() in ("true", "1")
    if code in (2, 3, 4, 8):
        return int(value)
    if code in (5, 6):
        return float(value)
    if code == 7:
        return Decimal(value)
    if code == 9:
        return str(UUID(value))
    return value


def _xml_encoding(raw):
    if raw.startswith((b"\xff\xfe", b"<\x00")):
        return "utf-16-le"
    if raw.startswith((b"\xfe\xff", b"\x00<")):
        return "utf-16-be"
    declaration = re.match(rb'(?:\xef\xbb\xbf)?<\?xml[^?]*encoding=["\']([^"\']+)', raw)
    return declaration[1].decode("ascii") if declaration else "utf-8"


def _xml_tree(data, encoding):
    parser = expat.ParserCreate()
    stack = []
    roots = []
    unit = len(">".encode(encoding))
    token = {char.encode(encoding): char for char in "\"'>"}
    cr, crlf = ("\r".encode(encoding), "\r\n".encode(encoding))

    def start(tag, attrs):
        node = XmlNode(tag, attrs, parser.CurrentByteIndex)
        (stack[-1].children if stack else roots).append(node)
        stack.append(node)

    def end(tag):
        stack.pop().end = parser.CurrentByteIndex

    def text(value):
        if stack:
            # GH_IO's XML reader preserves literal newlines in string items.
            if value == "\n" and data.startswith(cr, parser.CurrentByteIndex):
                value = "\r\n" if data.startswith(crlf, parser.CurrentByteIndex) else "\r"
            stack[-1].text.append(value)

    def reject_dtd(*args):
        raise ArchiveError("GHX 档案不能包含 DTD")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = reject_dtd
    parser.Parse(data, True)

    def position_after_tag(position):
        quote = None
        while position < len(data):
            char = token.get(data[position:position + unit])
            position += unit
            if quote:
                if char == quote:
                    quote = None
            elif char == ">":
                return position
            elif char:
                quote = char
        raise ArchiveError("GHX 档案标签无效")

    def make_chunk(node):
        chunk = Chunk(node.attributes["name"], int(node.attributes.get("index", -1)))
        for collection in node.children:
            if collection.tag == "items":
                for item in collection.children:
                    if item.tag != "item":
                        continue
                    code = int(item.attributes["type_code"])
                    start = position_after_tag(item.start)
                    empty = ""
                    if data[start - 2 * unit:start] == "/>".encode(encoding):
                        empty = data[item.start:start].decode(encoding)[:-2] + ">"
                        start = item.start
                    key = item.attributes["name"], int(item.attributes.get("index", -1))
                    chunk.items[key] = Item(code, _xml_value(code, item), start, item.end, empty)
            elif collection.tag == "chunks":
                chunk.children.extend(make_chunk(child) for child in collection.children if child.tag == "chunk")
        return chunk

    if roots[0].tag != "Archive":
        raise ArchiveError("文件不是 GHX 档案")
    return make_chunk(roots[0])


def _encode_binary(code, value):
    if code == 10:
        raw = value.encode("utf-8")
        return _length_prefix(len(raw)) + raw
    if code == 7:
        sign, digits, exponent = Decimal(str(value)).as_tuple()
        magnitude = int("".join(map(str, digits)))
        if exponent > 0:
            magnitude *= 10 ** exponent
        scale = max(0, -exponent)
        if scale > 28 or magnitude.bit_length() > 96:
            raise ArchiveError("滑块数值超出 GH Decimal 的精度")
        return struct.pack("<4I", *(magnitude >> shift & 0xffffffff for shift in (0, 32, 64)),
                           (sign << 31) | (scale << 16))
    return struct.pack("<" + FIXED[code], value)


@dataclass
class Archive:
    original: bytes
    payload: bytes
    root: Chunk
    format: str
    encoding: str = ""
    framing: int = -15
    tail: bytes = b""

    def serialize(self, changes=()):
        """Serialize the archive with optional (Item, value) replacements."""
        if not changes:
            return self.original
        edits = []
        for item, value in changes:
            if self.format == "ghx":
                string = str(value)
                if item.code == 1:
                    string = "true" if value else "false"
                elif item.code == 10:
                    string = escape(value, {"\r": "&#13;"})
                if item.empty_tag:
                    string = item.empty_tag + string + "</item>"
                replacement = string.encode(self.encoding, errors="xmlcharrefreplace")
            else:
                replacement = _encode_binary(item.code, value)
            edits.append((item.start, item.end, replacement))
        cursor = 0
        parts = []
        for start, end, replacement in sorted(edits):
            if start < cursor:
                raise ArchiveError("GH 档案写回位置重叠")
            parts.extend((self.payload[cursor:start], replacement))
            cursor = end
        parts.append(self.payload[cursor:])
        result = b"".join(parts)
        if self.format == "ghx":
            return result
        if self.framing == 31:
            return gzip.compress(result, mtime=0) + self.tail
        return zlib.compress(result, wbits=self.framing) + self.tail


def _read_bytes(data, format):
    try:
        if format == "ghx":
            encoding = _xml_encoding(data)
            return Archive(data, data, _xml_tree(data, encoding), format, encoding)
        for framing in (-15, 31, 15):
            decoder = zlib.decompressobj(framing)
            try:
                payload = decoder.decompress(data)
            except zlib.error:
                continue
            if decoder.eof and payload.startswith(b"\x04Root"):
                return Archive(data, payload, BinaryReader(payload).chunk(), format,
                               framing=framing, tail=decoder.unused_data)
        raise ArchiveError("文件不是有效的 GH 二进制档案")
    except ArchiveError:
        raise
    except (ValueError, ArithmeticError, KeyError, IndexError, LookupError, struct.error,
            expat.ExpatError, RecursionError) as exc:
        raise ArchiveError(f"无法读取 Grasshopper 档案结构（{type(exc).__name__}）") from exc


def read_archive(path):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in FORMATS:
        raise ArchiveError("请选择 .gh 或 .ghx 草图档案")
    return _read_bytes(path.read_bytes(), suffix[1:])


def _position(chunk):
    attrs = chunk.child("Attributes")
    bounds = attrs.value("Bounds")
    pivot = attrs.value("Pivot")
    if bounds and not all(math.isfinite(v) for v in bounds):
        bounds = None
    if pivot and not all(math.isfinite(v) for v in pivot):
        pivot = None
    if not pivot and bounds:
        pivot = bounds[:2]
    return pivot, bounds


def _numeric(value):
    return float(value) if isinstance(value, (int, float, Decimal)) and math.isfinite(value) else None


def _option(chunk):
    return {"name": chunk.value("Name", ""), "expression": chunk.value("Expression", "")}


def _parameter(container, obj, kind, connected):
    row = {"guid": obj["guid"], "param_type": kind, "name": obj["name"], "nickname": obj["nickname"],
           "is_named": bool(obj["nickname"].strip()) and
           obj["nickname"].strip().casefold() not in DEFAULT_NAMES[kind],
           "group_names": obj["group_names"], "meta": {}, "can_restore_value": True}
    if kind == "slider":
        slider = container.child("Slider")
        value = _numeric(slider.value("Value"))
        low, high = (_numeric(slider.value(key)) for key in ("Min", "Max"))
        digits = slider.value("Digits", 3)
        rounding = ROUNDING.get(slider.value("Interval", 0), "unknown")
        row["meta"] = {"min": low, "max": high, "digits": digits, "rounding": rounding}
        row["can_restore_value"] = None not in (value, low, high) and rounding != "unknown"
        display = str(slider.value("Value")) if value is not None else ""
        if display.endswith(".0"):
            display = display[:-2]
    elif kind == "toggle":
        value = container.value("ToggleValue")
        row["can_restore_value"] = type(value) is bool
        display = ("开 (True)" if value else "关 (False)") if value is not None else ""
    elif kind == "panel":
        value = container.value("UserText", "")
        row["meta"] = {"multiline": container.child("PanelProperties").value("Multiline", "\n" in value),
                       "is_input": not connected}
        row["is_input"] = not connected
        row["can_restore_value"] = not connected and ("UserText", -1) in container.items
        display = " / ".join(value.splitlines())
    else:
        options = [chunk for chunk in container.children if chunk.name == "ListItem"]
        value = [_option(chunk) for chunk in options if chunk.value("Selected", False)]
        row["meta"] = {"mode": container.value("ListMode"), "options": [_option(chunk) for chunk in options]}
        row["can_restore_value"] = bool(options) and all(("Selected", -1) in chunk.items for chunk in options)
        display = " / ".join(option["name"] for option in value)
    return {**row, "value": value, "display_value": display}


def _ports(container):
    """Component ports are immediate children of the parameter data chunk."""
    for parent in (container, container.child("ParameterData")):
        for child in parent.children:
            if child.name in ("InputParam", "OutputParam", "param_input", "param_output"):
                yield child


def _graph(archive):
    definition = archive.root.child("Definition").child("DefinitionObjects")
    if definition is EMPTY:
        raise ArchiveError("GH 档案缺少 DefinitionObjects")
    groups, objects, parameters, wires = [], [], [], []
    containers, kinds, port_owners = {}, {}, {}
    sources = []
    for chunk in definition.children:
        if chunk.name != "Object":
            continue
        container = chunk.child("Container")
        guid = container.value("InstanceGuid")
        type_guid = chunk.value("GUID")
        name = container.value("Name", chunk.value("Name", ""))
        nickname = container.value("NickName", "")
        kind = TYPES.get(type_guid)
        if not guid:
            # Keep proxy/plugin objects visible when they omit InstanceGuid.
            guid = f"object:{chunk.index}:{type_guid}"
        if guid in containers:
            raise ArchiveError("GH 档案含重复的对象 InstanceGuid")
        containers[guid] = container
        kinds[guid] = kind
        if kind == "group":
            color = container.value("Colour", (128, 219, 234, 254))
            groups.append({"guid": guid, "name": nickname or name, "color": "#%02x%02x%02x" % tuple(color[1:]),
                           "members": container.indexed("ID")})
            continue
        pivot, bounds = _position(container)
        objects.append({"guid": guid, "type_guid": type_guid, "name": name, "nickname": nickname,
                        "pivot": pivot, "bounds": bounds, "group_names": []})
        for port in (container, *_ports(container)):
            port_id = port.value("InstanceGuid", guid)
            port_owners[port_id] = guid
            sources.extend((item.value, port_id, index) for (name, index), item in port.items.items()
                           if name == "Source" and item.code == 9)
    members = {row["guid"]: set(row["members"]) for row in groups}
    for group_id, children in members.items():
        stack = list(children & members.keys())
        visited = {group_id}
        while stack:
            child = stack.pop()
            if child in visited:
                continue
            visited.add(child)
            children.update(members[child])
            stack.extend(members[child] & members.keys())
    for group in groups:
        group["object_guids"] = [obj["guid"] for obj in objects if obj["guid"] in members[group["guid"]]]
        group["object_count"] = len(group["object_guids"])
    connected = {target for _, target, _ in sources}
    for obj in objects:
        guid = obj["guid"]
        obj["group_names"] = [group["name"] for group in groups if guid in members[group["guid"]]]
        kind = kinds[guid]
        if kind:
            container = containers[guid]
            parameters.append(_parameter(container, obj, kind,
                                         guid in connected or container.value("SourceCount", 0) > 0))
    for source, target, index in sources:
        wires.append({"source_guid": source, "target_guid": target, "index": index,
                      "source_object_guid": port_owners.get(source), "target_object_guid": port_owners[target]})
    return {"format": archive.format, "groups": groups, "objects": objects, "wires": wires,
            "parameters": parameters, "object_count": len(objects), "group_count": len(groups),
            "wire_count": len(wires), "param_count": len(parameters),
            "named_param_count": sum(p["is_named"] for p in parameters)}, containers


def parse_script(path):
    archive = read_archive(path)
    return _graph(archive)[0]


def _topology_diff(old_ids, new_ids):
    return {"added": sorted(new_ids - old_ids), "deleted": sorted(old_ids - new_ids),
            "unchanged": sorted(old_ids & new_ids)}


def _wire_key(wire):
    return wire["source_guid"], wire["target_guid"], wire["index"]


def _structure(old, new, old_members, new_members):
    old_wires = {_wire_key(wire) for wire in old["wires"]
                 if old_members.intersection((wire["source_object_guid"], wire["target_object_guid"]))}
    new_wires = {_wire_key(wire) for wire in new["wires"]
                 if new_members.intersection((wire["source_object_guid"], wire["target_object_guid"]))}
    objects = _topology_diff(old_members, new_members)
    wires = _topology_diff(old_wires, new_wires)
    return {"objects": objects, "wires": wires, "old_object_count": len(old_members),
            "new_object_count": len(new_members), "old_wire_count": len(old_wires),
            "new_wire_count": len(new_wires),
            **{f"{label}_{action}": len(diff[action]) for label, diff in (("object", objects), ("wire", wires))
               for action in ("added", "deleted")}}


def compare_scripts(old_path, new_path):
    old, new = (parse_script(path) for path in (old_path, new_path))
    before, after = ({row["guid"]: row for row in graph["parameters"]} for graph in (old, new))
    parameters = []
    for guid in dict.fromkeys((*before, *after)):
        a, b = before.get(guid), after.get(guid)
        row = b or a
        delta = None
        if a is None:
            status = "added"
        elif b is None:
            status = "deleted"
        elif a["param_type"] != b["param_type"] or a["value"] != b["value"]:
            status = "modified"
        elif a["param_type"] == "slider" and a["meta"] != b["meta"]:
            status = "range_changed"
        else:
            status = "unchanged"
        if a and b and a["param_type"] == b["param_type"] == "slider" and None not in (a["value"], b["value"]):
            difference = Decimal(str(b["value"])) - Decimal(str(a["value"]))
            delta = _numeric(difference)
        parameters.append({**row, "status": status, "old": a, "new": b, "delta_number": delta,
                           "range_changed": bool(a and b and a["param_type"] == b["param_type"] == "slider"
                                                 and a["meta"] != b["meta"])})
    counts = Counter(row["status"] for row in parameters)
    old_groups, new_groups = ({row["guid"]: row for row in graph["groups"]} for graph in (old, new))
    old_ids, new_ids = ({row["guid"] for row in graph["objects"]} for graph in (old, new))
    groups = []
    for guid in dict.fromkeys((*old_groups, *new_groups)):
        a, b = old_groups.get(guid), new_groups.get(guid)
        old_members = set(a["object_guids"]) if a else set()
        new_members = set(b["object_guids"]) if b else set()
        summary = _structure(old, new, old_members, new_members)
        status = ("added" if a is None else "deleted" if b is None else
                  "modified" if a != b or any(summary[key] for key in
                                             ("object_added", "object_deleted", "wire_added", "wire_deleted"))
                  else "unchanged")
        groups.append({"guid": guid, "name": (b or a)["name"], "status": status, **summary})
    return {"param_summary": {key: counts[key] for key in
                              ("modified", "range_changed", "added", "deleted", "unchanged")},
            "parameters": parameters, "groups": groups, "components": _structure(old, new, old_ids, new_ids)}


def _item(chunk, name):
    return chunk.items.get((name, -1))


def _slider_edits(old, target, nickname):
    before, after = old.child("Slider"), target.child("Slider")
    value = before.value("Value")
    minimum, maximum = after.value("Min"), after.value("Max")
    actual = Decimal(str(value))
    mode = ROUNDING.get(after.value("Interval", 0))
    digits = after.value("Digits", 3)
    if (mode == "float" and actual.normalize().as_tuple().exponent < -digits
            or mode != "float" and actual != actual.to_integral_value()
            or mode == "even" and actual % 2 != 0
            or mode == "odd" and actual % 2 == 0):
        raise ArchiveError("旧值不符合当前滑块的精度或取整模式")
    edits = [(_item(after, "Value"), value)]
    warnings = []
    for field, limit, label, exceeded in (("Min", minimum, "下限", value < minimum),
                                          ("Max", maximum, "上限", value > maximum)):
        if exceeded:
            edits.append((_item(after, field), value))
            warnings.append(f"滑块「{nickname}」目标值 {value} 超出当前{label} {limit}，写回时将自动扩展{label}至 {value}")
    return edits, warnings


def _value_list_edits(source, target):
    wanted = Counter((row["name"], row["expression"]) for row in source["value"])
    options = [chunk for chunk in target.children if chunk.name == "ListItem"]
    edits = []
    # Prefer already selected identical options when the list contains duplicates.
    for option in sorted(options, key=lambda chunk: not chunk.value("Selected", False)):
        key = option.value("Name", ""), option.value("Expression", "")
        selected = wanted[key] > 0
        if selected:
            wanted[key] -= 1
        if selected != option.value("Selected", False):
            edits.append((_item(option, "Selected"), selected))
    if any(wanted.values()):
        raise ArchiveError("当前值列表中已不存在旧版的选项")
    if target.value("ListMode") != 0 and len(source["value"]) > 1:
        raise ArchiveError("当前值列表模式不能恢复多个选中项")
    return edits


def _restore_plan(source, target, param_guids):
    if param_guids is not None and (not isinstance(param_guids, (list, tuple, set))
                                   or any(not isinstance(value, str) for value in param_guids)):
        raise ArchiveError("param_guids 必须是参数 GUID 列表")
    old_graph, old_chunks = _graph(source)
    new_graph, new_chunks = _graph(target)
    old = {p["guid"]: p for p in old_graph["parameters"]}
    new = {p["guid"]: p for p in new_graph["parameters"]}
    edits, warnings, changes, skipped = [], [], [], []
    expected = {}
    for guid in old if param_guids is None else dict.fromkeys(param_guids):
        a, b = old.get(guid), new.get(guid)
        row = b or a or {"nickname": ""}
        kind = a["param_type"] if a else None
        try:
            if not a:
                raise ArchiveError("旧版本中没有该参数节点")
            if not b:
                raise ArchiveError("当前版本已删除该参数节点")
            if kind != b["param_type"]:
                raise ArchiveError("当前版本已更改参数类型")
            if not a["can_restore_value"] or not b["can_restore_value"]:
                raise ArchiveError("参数为只读或缺少可安全写回的字段")
            changed = a["value"] != b["value"]
            if kind == "slider":
                changed = old_chunks[guid].child("Slider").value("Value") != new_chunks[guid].child("Slider").value("Value")
            if changed:
                container = new_chunks[guid]
                if kind == "slider":
                    fields, notices = _slider_edits(old_chunks[guid], container, b["nickname"] or b["name"])
                    edits.extend(fields)
                    warnings.extend(notices)
                elif kind == "valuelist":
                    edits.extend(_value_list_edits(a, container))
                else:
                    field_name = "ToggleValue" if kind == "toggle" else "UserText"
                    edits.append((_item(container, field_name), a["value"]))
                expected[guid] = old_chunks[guid].child("Slider").value("Value") if kind == "slider" else a["value"]
            changes.append({"guid": guid, "nickname": b["nickname"], "param_type": kind,
                            "is_named": b["is_named"], "group_names": b["group_names"],
                            "current_display": b["display_value"], "target_display": a["display_value"],
                            "will_change": changed})
        except ArchiveError as exc:
            skipped.append({"guid": guid, "nickname": row["nickname"], "reason": str(exc)})
    blockers = [] if edits else ["没有可恢复的参数值变化"]
    preview = {"mode": "params", "can_execute": bool(edits), "blockers": blockers, "warnings": warnings,
               "param_changes": changes, "skipped_params": skipped,
               "summary": {"changed_param_count": len(expected), "skipped_count": len(skipped)}}
    return preview, edits, expected, new_graph


def preview_param_restore(old_path, target_path, param_guids=None):
    return _restore_plan(read_archive(old_path), read_archive(target_path), param_guids)[0]


def apply_param_restore(old_path, target_path, out_path, param_guids=None):
    source, target = read_archive(old_path), read_archive(target_path)
    out = Path(out_path)
    if out.suffix.lower() != "." + target.format:
        raise ArchiveError("恢复副本的扩展名必须与目标档案格式相同")
    if out.resolve() in (Path(old_path).resolve(), Path(target_path).resolve()):
        raise ArchiveError("参数恢复必须写入独立确认副本")
    preview, edits, expected, previous = _restore_plan(source, target, param_guids)
    if not preview["can_execute"]:
        raise ArchiveError(preview["blockers"][0])
    pending = out.with_name(f".{uuid4().hex}{out.suffix}")
    try:
        with pending.open("xb") as stream:
            stream.write(target.serialize(edits))
        reread = read_archive(pending)
        graph, containers = _graph(reread)
        if any(graph[key] != previous[key] for key in ("groups", "objects", "wires")):
            raise ArchiveError("恢复副本的画布结构校验失败")
        for p in graph["parameters"]:
            guid = p["guid"]
            if guid not in expected:
                continue
            actual, desired = p["value"], expected[guid]
            if p["param_type"] == "valuelist":
                actual, desired = (Counter((o["name"], o["expression"]) for o in options)
                                   for options in (actual, desired))
            if p["param_type"] == "slider":
                actual = Decimal(str(containers[guid].child("Slider").value("Value")))
                desired = Decimal(str(desired))
            if actual != desired:
                raise ArchiveError("恢复副本的参数值校验失败")
        pending.replace(out)
    finally:
        pending.unlink(missing_ok=True)
    return preview


def _svg_label(value):
    return escape(re.sub(r"[\x00-\x1f\ufffe\uffff]", " ", value))


def canvas_svg(parsed):
    objects = parsed["objects"]
    positions = {}
    for i, obj in enumerate(objects):
        pivot = obj["pivot"] or (120 * (i % 5), 80 * (i // 5))
        bounds = obj["bounds"] or (*pivot, 92, 22)
        x, y, w, h = bounds
        if obj["pivot"] and (not obj["bounds"] or (x == y == 0 and any(pivot))):
            x, y = pivot[0] - w / 2, pivot[1] - h / 2
        positions[obj["guid"]] = (x, y, max(w, 34), max(h, 18))
    frame = list(positions.values()) or [(0, 0, 1, 1)]
    left = min(x for x, _, _, _ in frame)
    top = min(y for _, y, _, _ in frame)
    width = max(x + w for x, _, w, _ in frame) - left
    height = max(y + h for _, y, _, h in frame) - top
    scale = min(600 / width, 310 / height, 1.5)
    ox, oy = (720 - width * scale) / 2, (420 - height * scale) / 2 + 7
    boxes = {guid: (ox + (x - left) * scale, oy + (y - top) * scale,
                    max(w * scale, 28), max(h * scale, 16)) for guid, (x, y, w, h) in positions.items()}
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="720" height="420" viewBox="0 0 720 420">',
             '<defs><pattern id="grid" width="20" height="20" patternUnits="userSpaceOnUse">'
             '<path d="M 20 0 H 0 V 20" fill="none" stroke="#E4EAF1" stroke-width="1"/></pattern></defs>',
             '<rect width="720" height="420" fill="#F8FAFC"/><rect width="720" height="420" fill="url(#grid)"/>',
             '<g font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="11">']
    for group in parsed["groups"]:
        members = [boxes[guid] for guid in group["object_guids"]]
        if not members:
            continue
        x = min(box[0] for box in members) - 12
        y = min(box[1] for box in members) - 25
        w = max(a + c for a, b, c, d in members) - x + 12
        h = max(b + d for a, b, c, d in members) - y + 12
        color = group["color"]
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="10" '
                     f'fill="{color}" fill-opacity=".25" stroke="{color}" stroke-opacity=".65"/>')
        parts.append(f'<text x="{x + 9:.1f}" y="{y + 16:.1f}" fill="#334155" font-weight="600">'
                     f'{_svg_label(group["name"])}</text>')
    for wire in parsed["wires"]:
        source = boxes.get(wire["source_object_guid"])
        dest = boxes.get(wire["target_object_guid"])
        if source is None or dest is None:
            continue
        x, y, w, h = source
        tx, ty, _, th = dest
        x, y, ty = x + w, y + h / 2, ty + th / 2
        bend = max(18, abs(tx - x) * .48)
        parts.append(f'<path d="M{x:.1f},{y:.1f} C{x + bend:.1f},{y:.1f} {tx - bend:.1f},{ty:.1f} '
                     f'{tx:.1f},{ty:.1f}" fill="none" stroke="#8FA5BE" stroke-width="1.5" opacity=".85"/>')
    named = {param["guid"] for param in parsed["parameters"] if param["is_named"]}
    for obj in objects:
        x, y, w, h = boxes[obj["guid"]]
        highlight = obj["guid"] in named
        label = obj["nickname"] or obj["name"]
        short = label if len(label) <= max(2, int(w / 8)) else label[:max(1, int(w / 8) - 1)] + "…"
        fill, edge, ink = ("#1D4ED8", "#1D4ED8", "#FFFFFF") if highlight else ("#FFFFFF", "#BBC9DA", "#26374A")
        parts.append(f'<g><title>{_svg_label(label)}</title><rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" '
                     f'height="{h:.1f}" rx="6" fill="{fill}" stroke="{edge}"/>'
                     f'<text x="{x + w / 2:.1f}" y="{y + h / 2 + 4:.1f}" text-anchor="middle" fill="{ink}">'
                     f'{_svg_label(short)}</text></g>')
    parts.append("</g></svg>")
    return "\n".join(parts).encode("utf-8")


def write_canvas_svg(parsed, out_path):
    Path(out_path).write_bytes(canvas_svg(parsed))


def working_summary(path):
    archive = read_archive(path)
    graph = _graph(archive)[0]
    return {**graph, "sha256": hashlib.sha256(archive.original).hexdigest(), "preview_kind": "svg"}
