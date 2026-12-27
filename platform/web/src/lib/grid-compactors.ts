// How the Monitor grid closes (or keeps) vertical gaps (Patch D74). The grid library (react-grid-layout 2.3.0) takes a
// `compactor`: `verticalCompactor` moves every block up as far as it can go ("Close vertical gaps automatically" on), and the
// compactor below is the free placement (off): a block stays where it was put, gaps are allowed, and blocks never overlap.
// Kept free of any library import (types only) so that it can be tested with plain `node --test`.

import type { Compactor, LayoutItem } from "react-grid-layout";

const collides = (a: LayoutItem, b: LayoutItem): boolean => a.i !== b.i && a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;

/**
 * Free placement: nothing moves up. Blocks are visited from the top (then from the left); one that overlaps a block already
 * placed is moved down to just below it. A layout without overlaps comes back unchanged. Every move puts a block below one more
 * block, so a block needs at most one pass per block already placed; the loop is bounded by that number, so that an input that
 * never settles still returns (a hang here would freeze the Monitor tab). `overlaps` is only replaced by the tests.
 */
export function compactFree(layout: readonly LayoutItem[], overlaps: (a: LayoutItem, b: LayoutItem) => boolean = collides): LayoutItem[] {
  const sorted = [...layout].sort((a, b) => a.y - b.y || a.x - b.x || a.i.localeCompare(b.i));
  const placed: LayoutItem[] = [];
  const out = new Map<string, LayoutItem>();
  for (const item of sorted) {
    const l: LayoutItem = { ...item, moved: false };
    for (let pass = 0; pass <= placed.length; pass++) {
      const hit = placed.find((o) => overlaps(l, o));
      if (!hit) break;
      l.y = hit.y + hit.h;
    }
    placed.push(l);
    out.set(l.i, l);
  }
  return layout.map((it) => out.get(it.i) as LayoutItem);
}

export const freeCompactor: Compactor = {
  type: null,
  allowOverlap: false,
  compact: (layout) => compactFree(layout),
};
