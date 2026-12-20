export const ARCHIVE_KEY = "recovery-archive";

/* Nodes are returned in insertion order. Reparenting can put a parent later
 * than a child, so use the IDs for edges and creation time for display. */
export function newestNodes(versions) {
  return [...versions].reverse().sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
}

/* Migration imported recovery copies as side leaves, all stamped with the
 * migration time. They are an archive, not branches. */
function isRecoveryCopy(v) {
  return v.kind === "checkpoint" && v.source === "migrated" && v.version_id.includes(".");
}

export function versionGraph(st, expanded = new Set(), selected = st.head) {
  const all = newestNodes(st.versions);
  const parents = new Set(all.map(v => v.parent_id));
  const archive = all.filter(v => isRecoveryCopy(v) && !parents.has(v.version_id) && v.version_id !== st.head);
  const archived = new Set(archive);
  const rows = all.filter(v => !archived.has(v));
  const byId = new Map(rows.map(v => [v.version_id, v]));
  const children = new Map();
  for (const v of rows) {
    if (!children.has(v.parent_id)) children.set(v.parent_id, []);
    children.get(v.parent_id).push(v);
  }
  const path = new Set();
  let count = 0, formal = false;
  for (let v = byId.get(st.head); v && !path.has(v.version_id); v = byId.get(v.parent_id)) {
    path.add(v.version_id);
    if (v.kind !== "checkpoint") formal = true;
    if (!formal) count++;
  }
  function tip(v) {
    const visited = new Set();
    while (children.has(v.version_id) && !visited.has(v.version_id)) {
      visited.add(v.version_id);
      v = children.get(v.version_id)[0];
    }
    return v;
  }
  function label(v) {
    const first = v;
    const seen = new Set();
    while (v && !seen.has(v.version_id)) {
      seen.add(v.version_id);
      if (v.branch_label || v.kind !== "checkpoint") return first.branch_label || v.branch_label || v.message || v.version_id;
      v = children.get(v.version_id)?.[0];
    }
    return first.branch_label || first.message || first.version_id;
  }
  /* Directory order: each line runs newest first, and side branches sit as
   * indented blocks right above the node they fork from. Checkpoints fold into
   * the row above them unless they are current, pinned, named or fork points. */
  const items = [], placed = new Set();
  function foldable(v, above) {
    return v.kind === "checkpoint" && !v.pinned && !v.branch_label &&
      children.get(v.version_id)?.length === 1 && path.has(v.version_id) === path.has(above.version_id);
  }
  function members(v) {
    const found = new Set([v]);
    for (const row of found) for (const child of children.get(row.version_id) || []) found.add(child);
    return [...found];
  }
  function addLine(root, lane) {
    const line = [];
    for (let v = root; v && !placed.has(v.version_id);) {
      placed.add(v.version_id);
      line.unshift(v);
      const next = children.get(v.version_id) || [];
      v = next.find(c => path.has(c.version_id)) || next[0];
    }
    for (let i = 0; i < line.length;) {
      const v = line[i];
      for (const child of children.get(v.version_id) || []) {
        if (child !== line[i - 1] && !placed.has(child.version_id)) addBranch(child, lane + 1, v);
      }
      let end = i + 1;
      while (end < line.length - (lane ? 0 : 1) && foldable(line[end], v)) end++;
      const folded = line.slice(i + 1, end);
      const key = v.version_id;
      const open = expanded.has(key) || folded.some(row => row.version_id === selected);
      items.push({ type: "node", v, lane, fold: folded.length ? { key, open, size: folded.length } : null });
      if (open) for (const row of folded) items.push({ type: "node", v: row, lane, folded: true });
      i = end;
    }
    if (line.length) items.at(-1).root = true;
  }
  function addBranch(child, lane, from) {
    const rows = members(child);
    const key = "closed:" + child.version_id;
    const open = !expanded.has(key) || rows.some(v => v.version_id === selected);
    items.push({ type: "branch", key, open, lane, from: from.version_id, size: rows.length, label: label(child), tip: tip(child) });
    if (open) addLine(child, lane);
    else {
      items.at(-1).root = true;
      for (const v of rows) placed.add(v.version_id);
    }
  }
  // The current line comes first, then any history with a separate origin.
  const roots = rows.filter(v => !byId.has(v.parent_id));
  roots.sort((a, b) => path.has(b.version_id) - path.has(a.version_id));
  for (const v of [...roots, ...rows]) if (!placed.has(v.version_id)) addLine(v, 0);

  const archiveOpen = expanded.has(ARCHIVE_KEY) || archive.some(v => v.version_id === selected);
  if (archive.length) items.push({ type: "archive", open: archiveOpen, size: archive.length, lane: 0 });
  if (archiveOpen) for (const v of archive) items.push({ type: "node", v, lane: 0, archived: true });
  return { items, children, path, count, tip, label, archive, archiveOpen };
}

export function comparisonBase(versions, v) {
  if (v.kind === "checkpoint") return v.parent_id;
  const byId = new Map(versions.map(row => [row.version_id, row]));
  const seen = new Set();
  let p = byId.get(v.parent_id);
  while (p?.kind === "checkpoint" && !seen.has(p.version_id)) {
    seen.add(p.version_id);
    p = byId.get(p.parent_id);
  }
  return p?.version_id;
}

export const ROW_HEIGHT = 28;
const LANE_WIDTH = 14;
export const laneX = lane => 9 + Math.min(lane, 8) * LANE_WIDTH;

/* Rows have a fixed height, so the lines need no layout measurement. */
export function drawGraph(svg, graph) {
  const y = index => index * ROW_HEIGHT + ROW_HEIGHT / 2;
  const paths = [], dots = [];
  const above = new Map();
  graph.items.forEach((item, i) => {
    if (item.archived || item.type === "archive") return;
    const x = laneX(item.lane);
    const active = item.type === "node" && graph.path.has(item.v.version_id);
    if (item.type === "node" || item.root) {
      const previous = above.get(item.lane);
      if (previous) paths.push(`<path class="${previous.active ? "active" : ""}" d="M${x},${y(previous.i)} V${y(i)}"/>`);
      above.set(item.lane, { i, active });
      const checkpoint = item.type === "branch" || item.v.kind === "checkpoint";
      dots.push(`<circle class="${active ? "active" : ""}" cx="${x}" cy="${y(i)}" r="${checkpoint ? 3 : 5}"/>`);
    }
    if (item.root) {
      above.delete(item.lane);
      if (item.lane) {
        const to = laneX(item.lane - 1), bottom = y(i) + ROW_HEIGHT / 2;
        if (x > to) paths.push(`<path d="M${x},${y(i)} V${bottom - 4} Q${x},${bottom + 4} ${to},${bottom + 4}"/>`);
      }
    }
  });
  svg.innerHTML = paths.join("") + dots.join("");
}
