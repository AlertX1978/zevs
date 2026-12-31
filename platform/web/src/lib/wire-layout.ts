// Builder "Auto layout": block positions such that no wire runs behind a block it is not connected to (a hidden
// wire looks connected to the wrong block). Columns by the graph's depth; inside a column the blocks are then moved
// up and down until the drawn curves are clear. Only positions come out: the strategy itself is not touched.
// Deterministic: the same blocks and wires give the same places, whatever the places were before.

/** a block as drawn: its size and where its ports sit, measured down from its top edge */
export interface Box {
  id: string;
  w: number;
  h: number;
  inY: Record<string, number>;
  outY: Record<string, number>;
}

export interface Wire {
  source: string;
  sourcePort: string;
  target: string;
  targetPort: string;
}

export type Positions = Map<string, { x: number; y: number }>;

export interface Layout {
  positions: Positions;
  /** wires that still run behind a block they are not connected to */
  hidden: number;
}

const ROW_GAP = 28; // between two blocks of a column
const MARGIN = 5; // a wire this close to a block counts as behind it
const HIDDEN_COST = 1e6;
/** work limit (moves tried, times blocks and wires). Counted, so that a slow computer gets the same picture as a fast one */
const WORK = 6e5;
/** and a time limit, because the page stands still meanwhile: only a very large graph on a slow computer gets there */
const MAX_MS = 3000;

/** the curve React Flow draws from a right-hand port to a left-hand port (getBezierPath, curvature 0.25) */
function curve(sx: number, sy: number, tx: number, ty: number): number[] {
  const d = tx - sx;
  const off = d >= 0 ? 0.5 * d : 0.25 * 25 * Math.sqrt(-d);
  const steps = Math.min(96, Math.max(16, Math.ceil((Math.abs(d) + Math.abs(ty - sy)) / 10)));
  const out: number[] = [];
  for (let i = 0; i <= steps; i++) {
    const t = i / steps;
    const u = 1 - t;
    const a = u * u * u;
    const b = 3 * u * u * t;
    const c = 3 * u * t * t;
    const e = t * t * t;
    out.push(a * sx + b * (sx + off) + c * (tx - off) + e * tx, (a + b) * sy + (c + e) * ty);
  }
  return out;
}

/** does the line through these points enter the rectangle? (Liang-Barsky per segment) */
function enters(pts: number[], x0: number, y0: number, x1: number, y1: number): boolean {
  for (let i = 2; i < pts.length; i += 2) {
    const ax = pts[i - 2];
    const ay = pts[i - 1];
    const dx = pts[i] - ax;
    const dy = pts[i + 1] - ay;
    let lo = 0;
    let hi = 1;
    const clip = (p: number, q: number) => {
      if (p === 0) return q >= 0;
      const r = q / p;
      if (p < 0) lo = Math.max(lo, r);
      else hi = Math.min(hi, r);
      return lo <= hi;
    };
    if (clip(-dx, ax - x0) && clip(dx, x1 - ax) && clip(-dy, ay - y0) && clip(dy, y1 - ay)) return true;
  }
  return false;
}

interface Link {
  from: number;
  to: number;
  sy: number;
  ty: number;
}

/** longest-path column of every connected block; `late` pulls blocks towards what reads them (shorter wires) */
function columns(count: number, links: Link[], late: "none" | "sources" | "all"): number[] {
  const col = new Array<number>(count).fill(0);
  for (let pass = 0; pass < count; pass++) {
    let changed = false;
    for (const l of links) {
      if (col[l.from] + 1 > col[l.to] && col[l.from] + 1 <= count) {
        col[l.to] = col[l.from] + 1;
        changed = true;
      }
    }
    if (!changed) break;
  }
  if (late === "none") return col;
  for (let pass = 0; pass < count; pass++) {
    let changed = false;
    for (let i = count - 1; i >= 0; i--) {
      if (late === "sources" && links.some((l) => l.to === i)) continue;
      const next = links.filter((l) => l.from === i).map((l) => col[l.to]);
      if (next.length && Math.min(...next) - 1 > col[i]) {
        col[i] = Math.min(...next) - 1;
        changed = true;
      }
    }
    if (!changed) break;
  }
  return col;
}

/** push the other blocks of a column away from the pinned one, keeping their order */
function settle(column: number[], boxes: Box[], y: number[], pinned: number) {
  const mid = (i: number) => y[i] + boxes[i].h / 2;
  const sorted = [...column].sort((a, b) => mid(a) - mid(b) || a - b);
  const at = sorted.indexOf(pinned);
  for (let k = at + 1; k < sorted.length; k++) y[sorted[k]] = Math.max(y[sorted[k]], y[sorted[k - 1]] + boxes[sorted[k - 1]].h + ROW_GAP);
  for (let k = at - 1; k >= 0; k--) y[sorted[k]] = Math.min(y[sorted[k]], y[sorted[k + 1]] - boxes[sorted[k]].h - ROW_GAP);
}

function arrange(boxes: Box[], links: Link[], late: "none" | "sources" | "all", gap: number, work: { left: number; until: number }) {
  const n = boxes.length;
  const col = columns(n, links, late);
  const cols: number[][] = [];
  for (let i = 0; i < n; i++) (cols[col[i]] ??= []).push(i);
  const x = new Array<number>(n).fill(0);
  let left = 0;
  for (const c of cols) {
    if (!c) continue;
    for (const i of c) x[i] = left;
    left += Math.max(...c.map((i) => boxes[i].w)) + gap;
  }

  // start: every column in the order of the ports it is wired to, each block level with its wires
  const y = new Array<number>(n).fill(0);
  for (const c of cols) {
    let top = 0;
    for (const i of c ?? []) {
      y[i] = top;
      top += boxes[i].h + ROW_GAP;
    }
  }
  for (let sweep = 0; sweep < 6; sweep++) {
    const forward = sweep % 2 === 0;
    const order = forward ? cols : [...cols].reverse();
    for (const c of order) {
      if (!c) continue;
      const want = new Map<number, number>();
      for (const i of c) {
        const ys = links.flatMap((l) => (forward && l.to === i ? [y[l.from] + l.sy - l.ty] : !forward && l.from === i ? [y[l.to] + l.ty - l.sy] : []));
        want.set(i, ys.length ? ys.reduce((a, b) => a + b, 0) / ys.length : y[i]);
      }
      const sorted = [...c].sort((a, b) => want.get(a)! - want.get(b)! || a - b);
      let bottom = -Infinity;
      for (const i of sorted) {
        y[i] = Math.max(want.get(i)!, bottom);
        bottom = y[i] + boxes[i].h + ROW_GAP;
      }
    }
  }

  // then move single blocks up and down (their column makes room) while that uncovers a wire or shortens the wires
  const pts: number[][] = [];
  const behind: Set<number>[] = links.map(() => new Set<number>());
  const draw = (e: number) => {
    const l = links[e];
    return curve(x[l.from] + boxes[l.from].w, y[l.from] + l.sy, x[l.to], y[l.to] + l.ty);
  };
  const isBehind = (e: number, i: number, p: number[]) => {
    const l = links[e];
    if (i === l.from || i === l.to) return false;
    const x0 = x[i] - MARGIN;
    const x1 = x[i] + boxes[i].w + MARGIN;
    const y0 = y[i] - MARGIN;
    const y1 = y[i] + boxes[i].h + MARGIN;
    const a = p[1];
    const b = p[p.length - 1];
    if (x1 < p[0] || x0 > p[p.length - 2] || y1 < Math.min(a, b) || y0 > Math.max(a, b)) return false;
    return enters(p, x0, y0, x1, y1);
  };
  const scan = (e: number, p: number[]) => {
    const set = new Set<number>();
    for (let i = 0; i < n; i++) if (isBehind(e, i, p)) set.add(i);
    return set;
  };
  links.forEach((_, e) => {
    pts[e] = draw(e);
    behind[e] = scan(e, pts[e]);
  });
  const height = () => Math.max(...y.map((v, i) => v + boxes[i].h)) - Math.min(...y);
  const total = () => {
    let cost = height() * 0.5;
    links.forEach((l, e) => (cost += behind[e].size * HIDDEN_COST + Math.abs(y[l.from] + l.sy - y[l.to] - l.ty)));
    return cost;
  };

  /** puts block i at `top`, keeps it when the whole picture gets better, else undoes it */
  let best = total();
  const tryMove = (i: number, top: number): boolean => {
    const column = cols[col[i]];
    const oldY = column.map((j) => y[j]);
    y[i] = top;
    settle(column, boxes, y, i);
    const moved = column.filter((j, k) => y[j] !== oldY[k]);
    if (!moved.length) return false;
    work.left -= n + links.length;
    if (performance.now() > work.until) work.left = 0;
    const undo: [number, number[], Set<number>][] = [];
    links.forEach((l, e) => {
      if (moved.includes(l.from) || moved.includes(l.to)) {
        undo.push([e, pts[e], behind[e]]);
        pts[e] = draw(e);
        behind[e] = scan(e, pts[e]);
        return;
      }
      let set = behind[e];
      for (const j of moved) {
        const now = isBehind(e, j, pts[e]);
        if (now === set.has(j)) continue;
        if (set === behind[e]) {
          undo.push([e, pts[e], set]);
          set = new Set(set);
        }
        if (now) set.add(j);
        else set.delete(j);
      }
      behind[e] = set;
    });
    const cost = total();
    if (cost < best - 0.5) {
      best = cost;
      return true;
    }
    column.forEach((j, k) => (y[j] = oldY[k]));
    for (const [e, p, set] of undo) {
      pts[e] = p;
      behind[e] = set;
    }
    return false;
  };

  const steps = [24, 60, 130, 260, 520];
  for (let pass = 0; pass < 40; pass++) {
    let changed = false;
    for (let i = 0; i < n && work.left > 0; i++) {
      const tops: number[] = [];
      links.forEach((l, e) => {
        if (l.to === i) tops.push(y[l.from] + l.sy - l.ty);
        if (l.from === i) tops.push(y[l.to] + l.ty - l.sy);
        // out of the way of a wire that runs behind this block
        if (behind[e].has(i)) {
          const ys = pts[e].filter((_, k) => k % 2 === 1 && pts[e][k - 1] >= x[i] - MARGIN && pts[e][k - 1] <= x[i] + boxes[i].w + MARGIN);
          if (ys.length) tops.push(Math.min(...ys) - boxes[i].h - MARGIN - 8, Math.max(...ys) + MARGIN + 8);
        }
      });
      const from = y[i];
      for (const s of steps) tops.push(from - s, from + s);
      for (const top of tops) {
        if (work.left <= 0) break;
        changed = tryMove(i, Math.round(top)) || changed;
      }
    }
    if (!changed || work.left <= 0) break;
  }
  const hidden = behind.filter((s) => s.size > 0).length;
  return { x, y, hidden };
}

export function wireLayout(all: Box[], wires: Wire[], limit = WORK, ms = MAX_MS): Layout {
  const wired = new Set(wires.flatMap((w) => [w.source, w.target]));
  const boxes = all.filter((b) => wired.has(b.id) || wires.length === 0);
  const loose = all.filter((b) => !boxes.includes(b));
  const index = new Map(boxes.map((b, i) => [b.id, i]));
  const links: Link[] = wires.flatMap((w) => {
    const from = index.get(w.source);
    const to = index.get(w.target);
    if (from === undefined || to === undefined) return [];
    return [{ from, to, sy: boxes[from].outY[w.sourcePort] ?? boxes[from].h / 2, ty: boxes[to].inY[w.targetPort] ?? boxes[to].h / 2 }];
  });

  const positions: Positions = new Map();
  let hidden = 0;
  let bottom = 0;
  if (boxes.length) {
    const work = { left: limit, until: performance.now() + ms };
    let best: ReturnType<typeof arrange> | null = null;
    // the most compact choice first; wider columns and other column choices only while a wire is still hidden
    search: for (const gap of [90, 160, 260]) {
      for (const late of ["sources", "none", "all"] as const) {
        const got = arrange(boxes, links, late, gap, work);
        if (!best || got.hidden < best.hidden) best = got;
        if (best.hidden === 0 || work.left <= 0) break search;
      }
    }
    const top = Math.min(...best!.y);
    boxes.forEach((b, i) => {
      positions.set(b.id, { x: best!.x[i], y: best!.y[i] - top });
      bottom = Math.max(bottom, best!.y[i] - top + b.h);
    });
    hidden = best!.hidden;
  }
  let left = 0;
  for (const b of loose) {
    positions.set(b.id, { x: left, y: boxes.length ? bottom + 60 : 0 });
    left += b.w + ROW_GAP * 2;
  }
  return { positions, hidden };
}
