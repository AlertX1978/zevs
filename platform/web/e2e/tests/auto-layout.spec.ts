// Builder, Auto layout: after the press no wire passes behind a block it is not connected to and no two blocks
// overlap (measured on the drawn page), and nothing of the strategy but the positions changes.

import { expect, test, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi, type GraphDoc } from "../mock-api.ts";

type Edge = GraphDoc["edges"][number];
const node = (id: string, type: string, params: Record<string, unknown> = {}) => ({ id, type, params, position: { x: 0, y: 0 } });
const edge = (source: string, source_port: string, target: string, target_port: string): Edge => ({ id: `e_${source}_${target}_${target_port}`, source, source_port, target, target_port });
const graph = (nodes: ReturnType<typeof node>[], edges: Edge[]) => ({ schema_version: 1, name: "e2e strategy", nodes, edges });

/** the example: the Price field goes to A of "Crosses above" and, through an EMA, to B */
const example = graph(
  [node("src", "bars"), node("px", "price"), node("ema", "ema"), node("up", "crosses_above"), node("buy", "market_buy"), node("size", "position_size")],
  [edge("src", "bar", "px", "bar"), edge("px", "value", "ema", "input"), edge("px", "value", "up", "a"), edge("ema", "value", "up", "b"), edge("up", "out", "buy", "when"), edge("size", "size", "buy", "size")],
);

/** the starter strategy of the Strategies page (lib/graph.ts, emaCrossTemplate) */
const starter = graph(
  [node("src", "bars"), node("px", "price"), node("fast", "ema", { period: 10 }), node("slow", "ema", { period: 30 }), node("up", "crosses_above"), node("dn", "crosses_below"), node("size", "position_size"), node("buy", "market_buy"), node("sell", "market_sell"), node("maxpos", "max_position")],
  [edge("src", "bar", "px", "bar"), edge("px", "value", "fast", "input"), edge("px", "value", "slow", "input"), edge("fast", "value", "up", "a"), edge("slow", "value", "up", "b"), edge("fast", "value", "dn", "a"), edge("slow", "value", "dn", "b"), edge("up", "out", "buy", "when"), edge("size", "size", "buy", "size"), edge("dn", "out", "sell", "when"), edge("size", "size", "sell", "size")],
);

/** wires drawn behind a block they are not connected to, and blocks on top of each other (canvas units) */
const faults = (page: Page, edges: Edge[]) =>
  page.evaluate((edges) => {
    const blocks = [...document.querySelectorAll<HTMLElement>(".react-flow__node")].map((el) => {
      const [x, y] = /translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)/.exec(el.style.transform)!.slice(1).map(Number);
      return { id: el.dataset.id!, x, y, w: el.offsetWidth, h: el.offsetHeight };
    });
    const hidden: string[] = [];
    for (const e of edges) {
      const path = document.querySelector<SVGPathElement>(`.react-flow__edge[data-id="${e.id}"] path.react-flow__edge-path`)!;
      const length = path.getTotalLength();
      for (const b of blocks) {
        if (b.id === e.source || b.id === e.target) continue;
        for (let s = 0; s <= length; s += 2) {
          const p = path.getPointAtLength(s);
          if (p.x > b.x && p.x < b.x + b.w && p.y > b.y && p.y < b.y + b.h) {
            hidden.push(`${e.id} behind ${b.id}`);
            break;
          }
        }
      }
    }
    const overlaps = blocks.flatMap((a, i) => blocks.slice(i + 1).filter((b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h).map((b) => `${a.id} on ${b.id}`));
    return { hidden, overlaps };
  }, edges);

for (const [name, doc] of [["the example", example], ["the starter strategy", starter]] as const) {
  test(`Auto layout, ${name}: every wire is clear and only the positions change`, async ({ page }) => {
    const api = await mockApi(page, { graph: doc });
    let saved: GraphDoc | null = null;
    await page.route(`**/api/strategies/${STRATEGY_ID}`, async (route) => {
      if (route.request().method() !== "PUT") return route.fallback();
      saved = (route.request().postDataJSON() as { graph: GraphDoc }).graph;
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ id: STRATEGY_ID, name: "e2e strategy", version: null }) });
    });
    await page.goto(`/builder?id=${STRATEGY_ID}`);
    await expect(page.locator(".react-flow__edge")).toHaveCount(doc.edges.length);
    await expect.poll(() => api.compiles.length).toBeGreaterThan(0);
    const before = api.compiles.length;
    await page.getByRole("button", { name: "Auto layout" }).click();
    await expect.poll(() => faults(page, doc.edges)).toEqual({ hidden: [], overlaps: [] });
    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => saved).not.toBeNull();
    const logic = (g: GraphDoc) => ({ nodes: g.nodes.map((n) => [n.id, n.type]), edges: g.edges });
    expect(logic(saved!)).toEqual(logic(doc));
    for (const n of saved!.nodes) expect(n.params).toMatchObject(doc.nodes.find((x) => x.id === n.id)!.params);
    expect(api.compiles.length).toBe(before); // the logic did not change: nothing is validated again
  });
}
