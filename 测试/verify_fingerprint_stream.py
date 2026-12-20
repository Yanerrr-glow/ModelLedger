"""Verify streamed Rhino fingerprint bytes and Python memory use with synthetic input."""

import hashlib
import json
from pathlib import Path
import sys
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import rhino_layer_fingerprint as fingerprint
from verify_layer_changes import Archive, EMPTY, Layer, model_object, sample


def old_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


class RecordedHash:
    def __init__(self, data=b""):
        self.chunks = [data]

    def update(self, data):
        self.chunks.append(data)

    def hexdigest(self):
        return b"".join(self.chunks)


def peak_memory(digest, value):
    tracemalloc.start()
    try:
        result = digest(value)
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


class StreamingFingerprintTests(unittest.TestCase):
    def test_json_bytes_match_on_character_and_array_boundaries(self):
        chunk = fingerprint._JSON_CHUNK_CHARS
        batch = fingerprint._JSON_BATCH_ITEMS
        escapes = "".join(map(chr, range(32))) + '"\\/\u4e2d\U0001f98f\ud800\udfff'
        boundary = "a" * (chunk - 1) + "\ud83e\udd8f" + "b" * (chunk - 2) + '\\"' + escapes * 17
        values = {
            "scalars": [None, True, 12, float("nan"), float("inf"), -0.0],
            "sorted nested dictionaries": [{"z": "\u6d4b\u8bd5", "a": {"b": 1, "a": 2}}, (1, 2)],
            "empty and escaped": ["", escapes, [], ()],
            "under one chunk": "a" * (chunk - 1),
            "exactly one chunk": "a" * chunk,
            "one character over": "a" * (chunk + 1),
            "surrogates and escapes across chunks": boundary,
            "adjacent large string elements": [boundary, boundary, ""],
            "large string between small values": ("small", boundary, {"z": False, "a": None}, ""),
            "large final element": ["", escapes, boundary],
            "strings that together exceed the chunk": ["a" * chunk, escapes],
            "under one batch": ["x"] * (batch - 1),
            "exactly one batch": ["x"] * batch,
            "one element over": ["x"] * (batch + 1),
            "multiple batches": [escapes] * (batch * 2 + 1),
        }
        for label, value in values.items():
            with self.subTest(label=label):
                expected = json.dumps(value, sort_keys=True).encode("utf-8")
                with patch.object(fingerprint, "hashlib", SimpleNamespace(sha256=RecordedHash)):
                    actual = fingerprint.fingerprint_digest(value)
                self.assertTrue(actual == expected, "fingerprint JSON bytes differ")

    def test_model_indexes_and_diagnostics_keep_the_previous_format(self):
        def from_json(value):
            return Layer(*json.loads(value))

        rhino = SimpleNamespace(FileIO=SimpleNamespace(SerializationOptions=SimpleNamespace),
                                Runtime=SimpleNamespace(CommonObject=SimpleNamespace(FromJSON=from_json)))
        system = SimpleNamespace(Guid=SimpleNamespace(Empty=EMPTY))
        objects = [model_object("1", None, visible=False), model_object("2", None)]
        archive = json.dumps({"data": "0中🦏" * fingerprint._JSON_CHUNK_CHARS}, ensure_ascii=False)
        for obj in objects:
            obj.Geometry = SimpleNamespace(ToJSON=lambda _: archive, GetBoundingBox=lambda _: None,
                                           UserData=SimpleNamespace(Count=0), GetType=lambda: SimpleNamespace(Name="Mesh"))
        model = sample([Layer("layer-id", 0, "Example")], objects, [Archive({"members": ["1", "2"]})])
        with patch.dict(sys.modules, Rhino=rhino, System=system):
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    previous_diagnostics = {}
                    with patch.object(fingerprint, "fingerprint_digest", old_digest):
                        previous = fingerprint.layer_fingerprints(model, previous_diagnostics, legacy=legacy)
                    diagnostics = {}
                    current = fingerprint.layer_fingerprints(model, diagnostics, legacy=legacy)
                    self.assertEqual(current, previous)
                    self.assertEqual(diagnostics, previous_diagnostics)
                    self.assertEqual(len(diagnostics), len(objects))
                    if not legacy:
                        self.assertEqual(current["algorithm"], fingerprint.LAYER_INDEX_ALGORITHM)

    def test_peak_python_allocation_is_bounded(self):
        geometry = '["synthetic archive", "' + "A" * (16 * 1024 * 1024) + '"]'
        values = {
            "geometry": geometry,
            "object fingerprint": ["guid", '{"attributes":true}', geometry],
            "layer content": [f"{number:064x}" for number in range(160_000)],
        }
        mib = 1024 * 1024
        for label, value in values.items():
            with self.subTest(label=label):
                expected, old_peak = peak_memory(old_digest, value)
                actual, streamed_peak = peak_memory(fingerprint.fingerprint_digest, value)
                print(f"{label}: {old_peak / mib:.2f} MiB -> {streamed_peak / mib:.2f} MiB", flush=True)
                self.assertEqual(actual, expected)
                self.assertLess(streamed_peak, 4 * mib)
                self.assertLess(streamed_peak, old_peak // 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
