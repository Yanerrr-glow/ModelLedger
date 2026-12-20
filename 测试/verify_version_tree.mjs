/* Offline checks for the version tree model. Fictional data. */
import assert from "node:assert/strict";
import { ARCHIVE_KEY, drawGraph, versionGraph } from "../src/ui/js/version-tree.js";

const point = (version_id, parent_id, source, at) => ({
  version_id, parent_id, source, kind: source ? "checkpoint" : "version",
  message: version_id, created_at: `2026-01-01T00:00:${at}Z`, sha256: version_id,
});
// Import stamps every recovery copy later than the real work.
const versions = [
  point("v1", null, null, "01"), point("v2", "v1", "migrated", "02"), point("v3", "v2", null, "03"),
  point("v3.1", "v3", "manual-save", "04"),
  point("v1.1", "v1", "migrated", "50"), point("v1.2", "v2", "migrated", "50"), point("v3.2", "v3", "migrated", "50"),
];
const rows = (graph) => graph.items.map((i) => i.type === "node" ? "  ".repeat(i.lane) + i.v.version_id + (i.fold ? `+${i.fold.size}` : "")
  : i.type === "branch" ? "  ".repeat(i.lane) + "branch" : i.type);
const graph = versionGraph({ versions, head: "v3.1" });
assert.equal(graph.tip(versions[0]).version_id, "v3.1");
assert.ok([...graph.children.values()].every((rows) => rows.length === 1));
assert.deepEqual([rows(graph), graph.archive.length, graph.archiveOpen], [["v3.1", "v3+1", "v1", "archive"], 3, false]);

const open = versionGraph({ versions, head: "v3.1" }, new Set([ARCHIVE_KEY]));
assert.deepEqual([open.items.length, open.items.findIndex((i) => i.type === "archive")], [7, 3]);
assert.equal(versionGraph({ versions, head: "v3.1" }, new Set(), "v1.1").archiveOpen, true);

// Continuing from a copy turns it into a normal branch.
assert.equal(versionGraph({ versions, head: "v1.1" }).children.get("v1").length, 2);
const grown = [...versions, point("v4", "v1.1", null, "55")];
assert.equal(versionGraph({ versions: grown, head: "v3.1" }).children.get("v1").length, 2);

// Directory: checkpoints fold under the row above, side branches indent above their fork.
const cp = (id, parent, at, extra = {}) => ({ ...point(id, parent, "agent", at), ...extra });
const forked = [
  point("v1", null, null, "01"), cp("v1.1", "v1", "02"), cp("v1.2", "v1.1", "03"), point("v2", "v1.2", null, "04"),
  cp("v2.1", "v2", "05"), cp("v2.2", "v2.1", "06"), point("v3", "v2", null, "07"), cp("v3.1", "v3", "08"), point("v4", "v3.1", null, "09"),
];
const list = (head, expanded, selected, versions = forked) => rows(versionGraph({ versions, head }, new Set(expanded), selected));
assert.deepEqual(list("v4"), ["v4+1", "v3", "  branch", "  v2.2+1", "v2+2", "v1"]);
assert.deepEqual(list("v4", ["v2"]), ["v4+1", "v3", "  branch", "  v2.2+1", "v2+2", "v1.2", "v1.1", "v1"]);
assert.deepEqual(list("v4", ["closed:v2.1"]), ["v4+1", "v3", "  branch", "v2+2", "v1"]);
// A selected node is always reachable.
assert.deepEqual(list("v4", ["closed:v2.1"], "v2.1"), ["v4+1", "v3", "  branch", "  v2.2+1", "  v2.1", "v2+2", "v1"]);
// The current line is the trunk; the other line becomes the branch.
assert.deepEqual(list("v2.2"), ["v2.2+1", "  branch", "  v4+1", "  v3", "v2+2", "v1"]);
// Going back along one line keeps later nodes visible without inventing a branch.
assert.deepEqual(list("v1.1"), ["v4+1", "v3", "  branch", "  v2.2+1", "v2+1", "v1.1", "v1"]);
// Pinned and named checkpoints stay visible.
assert.deepEqual(list("v2", [], "v2", forked.slice(0, 4).map((v) => v.version_id === "v1.1" ? { ...v, pinned: true } : v)), ["v2+1", "v1.1", "v1"]);
// Every node is reachable exactly once when everything is open, also with a missing parent.
const odd = [...forked, point("v5", "gone", null, "10"), cp("v5.1", "v5", "11")];
const all = versionGraph({ versions: odd, head: "v4" }, new Set(odd.map((v) => v.version_id)));
assert.deepEqual(all.items.filter((i) => i.type === "node").map((i) => i.v.version_id).sort(), odd.map((v) => v.version_id).sort());
const svg = {};
drawGraph(svg, all);
assert.equal(svg.innerHTML.match(/<circle/g).length, odd.length);
assert.ok(!/NaN|undefined/.test(svg.innerHTML));
console.log("PASS recovery archive, branch tips, continued copy, compact directory");
