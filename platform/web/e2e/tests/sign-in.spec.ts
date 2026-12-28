// The own password and two-step sign-in: the sign-in page, /welcome and the Settings card. /api is mocked.

import { expect, test, type Page, type Route } from "@playwright/test";
import { mockApi } from "../mock-api.ts";

const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

interface Sent {
  path: string;
  body: Record<string, unknown>;
}

/** Sign-in routes over the usual mock; `signedIn` is what the session probe says until a sign-in succeeds. */
async function mockSignIn(page: Page, answers: Record<string, (body: Record<string, unknown>) => [unknown, number?]> = {}, signedIn = false) {
  await mockApi(page);
  const state = { signedIn, sent: [] as Sent[] };
  await page.route("**/api/auth/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^\/api\/auth\//, "");
    if (route.request().method() === "GET") {
      if (path === "session") return json(route, state.signedIn ? { authenticated: true, csrf_token: "t", expires_at: 4102444800 } : { authenticated: false });
      if (path === "state") return answers.state ? json(route, ...answers.state({})) : json(route, { own_password: false });
      if (path === "sign-in") return answers["sign-in"] ? json(route, ...answers["sign-in"]({})) : json(route, { own_password: true, two_step: false, recovery_left: 0 });
      return route.fallback();
    }
    const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
    state.sent.push({ path, body });
    const [answer, status = 200] = answers[path]?.(body) ?? [{ error: "not_mocked", message: path }, 404];
    if (status === 200 && (answer as { authenticated?: boolean }).authenticated) state.signedIn = true;
    return json(route, answer, status);
  });
  return state;
}

const session = { authenticated: true, csrf_token: "t", expires_at: 4102444800 };

test("the sign-in page names no file and says how to get back", async ({ page }) => {
  await mockSignIn(page);
  await page.goto("/login");
  await expect(page.locator(".login-card")).toContainText("Reset Zevs password");
  await expect(page.locator(".login-card")).toContainText("You can always close a position on Bybit itself.");
  await expect(page.locator(".login-card")).not.toContainText(".env");
  await expect(page.locator(".login-card")).not.toContainText("PLATFORM_PASSWORD");
});

test("without an own password the sign-in page says how to choose one", async ({ page }) => {
  await mockSignIn(page);
  await page.goto("/login");
  await expect(page.locator(".login-card")).toContainText("No password chosen yet? Open Zevs from the Start menu");
  await expect(page.locator(".login-card")).toContainText("A page opens where you choose one.");
  await expect(page.locator(".login-card")).toContainText("Running strategies go on.");
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
});

test("with an own password the sign-in page does not offer to choose one", async ({ page }) => {
  await mockSignIn(page, { state: () => [{ own_password: true }] });
  await page.goto("/login");
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await expect(page.locator(".login-card")).not.toContainText("No password chosen yet?");
});

test("Settings: no two-step sign-in without an own password", async ({ page }) => {
  await mockSignIn(page, { "sign-in": () => [{ own_password: false, two_step: false, recovery_left: 0 }] }, true);
  await page.goto("/settings#settings-signin");
  const card = page.getByTestId("settings-card-signin");
  await expect(card).toContainText("Choose your own password first.");
  await expect(card.getByRole("button", { name: "Set up two-step sign-in" })).toHaveCount(0);
});

test("a damaged sign-in file is said on the page", async ({ page }) => {
  await mockSignIn(page, { state: () => [{ error: "sign_in_damaged", message: "Sign-in is locked: use Reset Zevs password." }, 503] });
  await page.goto("/login");
  await expect(page.locator(".login-card")).toContainText("Sign-in is locked");
});

test("after the starting password an own one is offered, with Later", async ({ page }) => {
  const s = await mockSignIn(page, { login: () => [{ ...session, choose_password: true }] });
  await page.goto("/login");
  await page.getByLabel("Password", { exact: true }).fill("starting");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/welcome/);
  await page.getByRole("button", { name: "Later" }).click();
  await expect(page).toHaveURL(/\/strategies/);
  expect(s.sent.map((x) => x.path)).toEqual(["login"]);
});

test("with an own password there is no offer", async ({ page }) => {
  await mockSignIn(page, { login: () => [{ ...session, choose_password: false }] });
  await page.goto("/login");
  await page.getByLabel("Password", { exact: true }).fill("my own long password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/strategies/);
});

test("a first link leaves the address at once, saves the password and signs in", async ({ page }) => {
  const s = await mockSignIn(page, { first: () => [session] });
  await page.goto("/welcome#once=abcDEF_123-x");
  await expect(page.getByLabel("New password")).toBeVisible();
  expect(page.url()).not.toContain("once");
  await expect(page.getByRole("button", { name: "Later" })).toHaveCount(0);
  await page.getByLabel("New password").fill("short");
  await page.getByLabel("The same again").fill("short");
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.locator(".login-card")).toContainText("At least 10 characters.");
  expect(s.sent).toEqual([]);
  await expect(page.getByLabel("New password")).toHaveAttribute("type", "password");
  await page.getByRole("button", { name: "Show password" }).click();
  await expect(page.getByLabel("New password")).toHaveAttribute("type", "text");
  await page.getByLabel("New password").fill("my own long password");
  await page.getByLabel("The same again").fill("my own long password");
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page).toHaveURL(/\/strategies/);
  expect(s.sent).toEqual([{ path: "first", body: { value: "abcDEF_123-x", password: "my own long password" } }]);
  expect(await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }]))).not.toContain("abcDEF_123-x");
});

test("a used link says where a new one comes from", async ({ page }) => {
  await mockSignIn(page, { first: () => [{ error: "link_used", message: "x" }, 409] });
  await page.goto("/welcome#once=abc");
  await page.getByLabel("New password").fill("my own long password");
  await page.getByLabel("The same again").fill("my own long password");
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.locator(".login-card")).toContainText("from the Start menu");
  await page.getByRole("link", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/login/);
});

test("/welcome without a link and without the offer goes to the sign-in page", async ({ page }) => {
  await mockSignIn(page);
  await page.goto("/welcome");
  await expect(page).toHaveURL(/\/login/);
});

test("the second step: a wrong code says the time, a right one signs in", async ({ page }) => {
  const s = await mockSignIn(page, {
    login: () => [{ authenticated: false, code_required: true, ticket: "T1", recovery_only: false }],
    code: (b) => (b.code === "123456" ? [session] : [{ error: "invalid_code", message: "The code was not accepted.", now: 1_800_000_000 }, 403]),
  });
  await page.goto("/login");
  await page.getByLabel("Password", { exact: true }).fill("my own long password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByLabel("Code", { exact: true }).fill("000000");
  await page.getByRole("button", { name: "Confirm" }).click();
  await expect(page.locator(".login-card")).toContainText("This computer says");
  await page.getByLabel("Code", { exact: true }).fill("123456");
  await page.getByRole("button", { name: "Confirm" }).click();
  await expect(page).toHaveURL(/\/strategies/);
  expect(s.sent.at(-1)).toEqual({ path: "code", body: { ticket: "T1", code: "123456" } });
});

test("an ended ticket asks for the password again", async ({ page }) => {
  await mockSignIn(page, {
    login: () => [{ authenticated: false, code_required: true, ticket: "T1", recovery_only: true }],
    code: () => [{ error: "ticket_expired", message: "Enter your password again." }, 401],
  });
  await page.goto("/login");
  await page.getByLabel("Password", { exact: true }).fill("my own long password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.locator(".login-card")).toContainText("Enter a recovery code.");
  await page.getByLabel("Code", { exact: true }).fill("aaaa");
  await page.getByRole("button", { name: "Confirm" }).click();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();
  await expect(page.locator(".login-card")).toContainText("Enter your password again.");
});

test("Settings: change the password, switch two-step on and off, sign out everywhere", async ({ page }) => {
  const status = { own_password: true, two_step: false, recovery_left: 0 };
  const codes = ["aaaa-bbbb-cccc-dddd", "eeee-ffff-gggg-hhhh"];
  const s = await mockSignIn(
    page,
    {
      "sign-in": () => [status],
      password: () => [session],
      "two-step/start": () => [{ secret: "JBSWY3DPEHPK3PXP", uri: "otpauth://totp/Zevs?secret=JBSWY3DPEHPK3PXP&issuer=Zevs", qr: ["101", "010", "101"] }],
      "two-step/confirm": () => {
        status.two_step = true;
        status.recovery_left = 2;
        return [{ ...session, recovery_codes: codes }];
      },
      "two-step/off": () => {
        status.two_step = false;
        return [{ two_step: false }];
      },
      everywhere: () => [session],
    },
    true,
  );
  await page.goto("/settings#settings-signin");
  const card = page.getByTestId("settings-card-signin");
  const change = card.getByRole("form", { name: "Change password" });
  await change.getByLabel("Your present password").fill("my own long password");
  await change.getByLabel("New password").fill("another long password");
  await change.getByLabel("The same again").fill("another long password");
  await change.getByRole("button", { name: "Save password" }).click();
  await expect(change.getByLabel("New password")).toHaveValue("");

  const start = card.getByRole("form", { name: "Start two-step sign-in" });
  await start.getByLabel("Your present password").fill("another long password");
  await start.getByRole("button", { name: "Set up two-step sign-in" }).click();
  await expect(card.getByRole("img", { name: /QR code/ })).toBeVisible();
  await expect(card.getByTestId("totp-secret")).toHaveText("JBSWY3DPEHPK3PXP");
  await card.getByLabel("Code", { exact: true }).fill("123456");
  await card.getByRole("button", { name: "Switch on" }).click();
  await expect(card.getByTestId("recovery-codes")).toContainText(codes[0]);
  const [download] = await Promise.all([page.waitForEvent("download"), card.getByRole("button", { name: "Save as file" }).click()]);
  expect(download.suggestedFilename()).toBe("zevs-recovery-codes.txt");
  await card.getByRole("button", { name: "I kept them" }).click();
  await expect(card.getByTestId("recovery-codes")).toHaveCount(0);

  const off = card.getByRole("form", { name: "Switch two-step sign-in off" });
  await expect(off).toContainText("Recovery codes left: 2.");
  await off.getByLabel("Your present password").fill("another long password");
  await off.getByLabel("Code", { exact: true }).fill("654321");
  await off.getByRole("button", { name: "Switch off" }).click();
  await expect(card.getByRole("form", { name: "Start two-step sign-in" })).toBeVisible();

  await card.getByRole("button", { name: "Sign out everywhere" }).click();
  await expect(page.getByText("All other browsers are signed out")).toBeVisible();
  await expect(card).toContainText("keeps showing until it is reloaded");
  expect(s.sent.map((x) => x.path)).toEqual(["password", "two-step/start", "two-step/confirm", "two-step/off", "everywhere"]);
});
