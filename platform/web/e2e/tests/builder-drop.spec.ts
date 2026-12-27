// A connection dropped on an input port must land on THAT port. Port rows are on a 22 px pitch; if the
// hit areas of input A and input B overlapped, a drop on A could connect B and silently invert the
// comparison. These tests perform real mouse drags in a browser against the BUILT static export and read
// the graph the app sends to /api/compile (what would be validated, saved and deployed).

import { expect, test as base, type Page } from "@playwright/test";
import { STRATEGY_ID, mockApi, type MockApi } from "../mock-api.ts";

// A drag within 40 px of the canvas edge makes React Flow pan the canvas (autoPanOnConnect), and the target point
// measured before the drag is then somewhere else. In a 1280 px window "Fit" leaves the two nodes that close to the
// edges, so this file uses a wider one.
base.use({ viewport: { width: 1600, height: 900 } });

const NODE = (id: string) => `.react-flow__node[data-id="${id}"]`;
const HANDLE = (node: string, id: string) => `${NODE(node)} .react-flow__handle[data-handleid="${id}"]`;
const PITCH = 22; // flow units between port rows (.sn-port 20px + 2px gap)

const test = base.extend<{ api: MockApi }>({
  api: async ({ page }, use) => {
    await use(await mockApi(page));
  },
});

async function openBuilder(page: Page, zoomOut: boolean) {
  await page.goto(`/builder?id=${STRATEGY_ID}`);
  await page.locator(".pal-item", { hasText: "Constant" }).click();
  await page.locator(".pal-item", { hasText: "Greater than" }).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(2);
  await page.getByRole("button", { name: "Fit", exact: true }).click(); // both nodes fully inside the canvas
  await page.waitForTimeout(500);
  if (zoomOut) {
    await page.locator(".react-flow__controls-zoomout").click();
    await page.locator(".react-flow__controls-zoomout").click();
    await page.waitForTimeout(600); // zoom animation
  }
}

async function centre(page: Page, selector: string) {
  const b = await page.locator(selector).boundingBox();
  if (!b) throw new Error(`no box for ${selector}`);
  return { x: b.x + b.width / 2, y: b.y + b.height / 2 };
}

/** canvas zoom: screen px per flow unit */
const zoomOf = (page: Page) =>
  page.evaluate(() => new DOMMatrix(getComputedStyle(document.querySelector(".react-flow__viewport")!).transform).a);

/** drag from the Constant's output to a point (dx, dy) FLOW units away from the centre of `target` */
async function dragTo(page: Page, target: string, dx: number, dy: number) {
  const z = await zoomOf(page);
  const from = await centre(page, HANDLE("constant", "value"));
  const to = await centre(page, target);
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(from.x + 30, from.y + 30, { steps: 4 });
  await page.mouse.move(to.x + dx * z, to.y + dy * z, { steps: 12 });
  await page.mouse.up();
}

/** edges of the latest graph the app sent for validation (live validation is debounced by ~1.1 s) */
async function edgesSent(page: Page, api: MockApi) {
  await page.waitForTimeout(1900);
  return (api.compiles.at(-1)?.edges ?? []).map((e) => `${e.source}.${e.source_port}>${e.target}.${e.target_port}`);
}

for (const zoomOut of [false, true]) {
  test.describe(`canvas ${zoomOut ? "zoomed out (x0.69)" : "at fitted zoom"}`, () => {
    test.beforeEach(async ({ page, api }) => {
      void api;
      await openBuilder(page, zoomOut);
    });

    test("input rows are 22 flow units apart and the hit areas (20px circles) cannot overlap", async ({ page }) => {
      const z = await zoomOf(page);
      const a = await centre(page, HANDLE("greater_than", "a"));
      const b = await centre(page, HANDLE("greater_than", "b"));
      expect((b.y - a.y) / z).toBeCloseTo(PITCH, 0);
      const before = await page.evaluate((sel) => parseFloat(getComputedStyle(document.querySelector(sel)!, "::before").width), HANDLE("greater_than", "a"));
      expect(before).toBeLessThanOrEqual(PITCH - 2);
    });

    test("hovering a handle does not move it", async ({ page }) => {
      for (const sel of [HANDLE("greater_than", "a"), HANDLE("greater_than", "b"), HANDLE("greater_than", "out"), HANDLE("constant", "value")]) {
        const before = await centre(page, sel);
        await page.mouse.move(before.x, before.y);
        await page.waitForTimeout(250);
        const after = await centre(page, sel);
        expect(Math.abs(after.x - before.x)).toBeLessThan(0.01);
        expect(Math.abs(after.y - before.y)).toBeLessThan(0.01);
      }
    });

    // Expected result = the NEAREST input by centre distance (tie at PITCH/2 is not exercised).
    for (const off of [0, 3, 4, 6, 8, 9, 13, 15, 18]) {
      const nearA = off < PITCH / 2;
      test(`drop ${off}px below the centre of input A connects ${nearA ? "A" : "B"}`, async ({ page, api }) => {
        await dragTo(page, HANDLE("greater_than", "a"), 0, off);
        expect(await edgesSent(page, api)).toEqual([`constant.value>greater_than.${nearA ? "a" : "b"}`]);
      });
      test(`drop ${off}px above the centre of input B connects ${nearA ? "B" : "A"}`, async ({ page, api }) => {
        await dragTo(page, HANDLE("greater_than", "b"), 0, -off);
        expect(await edgesSent(page, api)).toEqual([`constant.value>greater_than.${nearA ? "b" : "a"}`]);
      });
    }

    test("a drop just left of the node edge, level with input B, snaps to B", async ({ page, api }) => {
      await dragTo(page, HANDLE("greater_than", "b"), -10, 0);
      expect(await edgesSent(page, api)).toEqual(["constant.value>greater_than.b"]);
    });

    test("a drop far from every handle connects nothing", async ({ page, api }) => {
      await dragTo(page, HANDLE("greater_than", "a"), -80, -60);
      expect(await edgesSent(page, api)).toEqual([]);
    });
  });
}

test("output dropped on an output explains the direction rule and connects nothing", async ({ page, api }) => {
  await openBuilder(page, false);
  await page.locator(".pal-item", { hasText: "Constant" }).click();
  await expect(page.locator(".react-flow__node")).toHaveCount(3);
  const ids = await page.locator(".react-flow__node").evaluateAll((els) => els.map((e) => e.getAttribute("data-id") ?? ""));
  const second = ids.find((i) => i.startsWith("constant") && i !== "constant")!;
  const from = await centre(page, HANDLE("constant", "value"));
  const to = await centre(page, HANDLE(second, "value"));
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(to.x, to.y, { steps: 12 });
  await page.mouse.up();
  await expect(page.getByText("Connect an output (right side) to an input (left side).")).toBeVisible();
  expect(await edgesSent(page, api)).toEqual([]);
});

test("only mocked endpoints were used", async ({ page, api }) => {
  await openBuilder(page, false);
  await page.waitForTimeout(500);
  expect(api.unmocked).toEqual([]);
});
