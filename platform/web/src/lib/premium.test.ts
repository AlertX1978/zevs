// Unit tests of the Premium page's model (spec 2.5, 5.6, 10.1). Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CONNECT_PATH,
  PENDING_KEY,
  REFUSED,
  afterLogin,
  clockLine,
  connectionError,
  goesToPayment,
  internetLine,
  keepPending,
  parseFragment,
  premiumBox,
  readPending,
  reasonText,
  restartQuestion,
  sameRunning,
  waitForConnection,
  SILENT,
  FAST_POLL_MS,
  IDLE_POLL_MS,
  PAYMENT_POLL_MS,
  lineState,
  needsReload,
  removedUnderThePage,
  pollMs,
  refusedText,
  removeQuestion,
  storedLine,
  NOT_CONNECTED,
  WAIT_AT_MOST_MS,
  type ConnectResult,
  type PremiumStatus,
  type Store,
} from "./premium.ts";

const DAY = 86400;
const AT = Date.UTC(2026, 11, 27, 12) / 1000;

type Change = { [K in keyof PremiumStatus]?: PremiumStatus[K] extends unknown[] ? PremiumStatus[K] : PremiumStatus[K] extends object ? Partial<PremiumStatus[K]> : PremiumStatus[K] };

function status(change: Change = {}): PremiumStatus {
  return {
    agent: change.agent ?? "ok",
    test_shop: false,
    clock_off_seconds: change.clock_off_seconds ?? 0,
    connection: { state: "none", url: "", check: "482 177", expires_at: null, name: "", account: "", error: "", trying_again: false, next_at: null, ...change.connection },
    licence: { state: "none", reason: "", renewed_at: null, valid_until: null, ...change.licence },
    order: change.order ?? "none",
    package: { state: "none", version: "", previous: "", done: 0, total: 0, error: "", numbers: {}, parts_down: [], ...change.package },
    running: change.running ?? [],
    autopilot_running: change.autopilot_running ?? 0,
  };
}

const PAID = { state: "active" as const, renewed_at: AT, valid_until: AT + 14 * DAY };
const CONNECTED = { state: "connected" as const, account: "a***@example.com" };

test("every state has one box, its title of 10.1 and at most one main button", () => {
  const cases: [Change, string, string[]][] = [
    [{}, "Get Premium", ["Get Premium", "I have a code"]],
    [{ connection: { state: "waiting" } }, "Continue in your browser", ["Open the page again", "I have a code", "Cancel"]],
    [{ connection: CONNECTED }, "Waiting for your payment", ["Open the payment page", "Check now", "Use another account"]],
    [{ connection: CONNECTED, order: "confirming" }, "We see your payment", ["Check now"]],
    [{ connection: CONNECTED, order: "review" }, "We are looking at your payment", ["Open my account"]],
    [{ licence: PAID, package: { state: "downloading", done: 3.1 * 1048576, total: 9.6 * 1048576 } }, "Downloading Premium", []],
    [{ licence: PAID, package: { state: "checking" } }, "Checking the download", []],
    [{ licence: PAID, connection: CONNECTED }, "Zevs fetches Premium", ["Check now"]],
    [{ licence: PAID, package: { state: "ready", version: "1.1.0.1" } }, "Premium 1.1.0.1 is ready", ["Restart now", "Later"]],
    [{ licence: PAID, package: { state: "ready", version: "1.1.0.2", previous: "1.1.0.1" } }, "A new Premium version is ready: 1.1.0.2", ["Restart now", "Later"]],
    [{ licence: PAID, package: { state: "starting" } }, "Zevs restarts", []],
    [{ licence: PAID, package: { state: "active", version: "1.1.0.1" } }, "Premium is on", ["Disconnect this computer", "Remove Premium"]],
    [{ licence: { ...PAID, state: "offline" }, package: { state: "active" } }, "Premium works without internet until 10 January 2027", ["Check now"]],
    [{ licence: { state: "paused" } }, "Premium is paused", ["Check now"]],
    [{ licence: { state: "ended" } }, "Your licence has ended", ["Open my account"]],
    [{ licence: { state: "moved" } }, "Premium is on another computer now", ["Connect this computer"]],
    [{ licence: { state: "moved", reason: "disconnected" } }, "This computer is disconnected", ["Connect this computer", "Remove Premium"]],
    [{ licence: { state: "reconnect" } }, "Please connect this computer again", ["Connect again", "Use another account"]],
    [{ licence: PAID, package: { state: "waiting_for_version", version: "1.2.0" } }, "Premium for Zevs 1.2.0 is not ready yet", ["Check now"]],
    [{ licence: PAID, package: { state: "failed", error: "signature" } }, "Premium could not be installed", ["Try again", "Get help"]],
    [{ licence: PAID, package: { state: "rolled_back", to: "free" } }, "The new version did not start", ["Try again", "Get help"]],
    [{ agent: "silent" }, "The licence service does not answer", []],
    [{ agent: "silent", package: { state: "rolled_back", to: "free" } }, "The new version did not start", ["Get help"]],
  ];
  for (const [change, title, labels] of cases) {
    const box = premiumBox(status(change));
    assert.equal(box.title, title);
    assert.deepEqual(box.buttons.map((b) => b.label), labels, title);
    assert.ok(box.buttons.filter((b) => b.primary).length <= 1, title);
  }
});

test("a refund that was asked for: its own words, and nothing that goes on by itself", () => {
  const asked: Change = { connection: CONNECTED, licence: { state: "ended", reason: "refund_requested" } };
  const words =
    "You asked for a refund. Premium is stopped. If you want to keep it, press Keep Premium in your account on zevs.app.";
  // also with a package on this computer, a new one that waits, or a computer that was connected while asking
  for (const change of [{}, { package: { state: "active" } }, { package: { state: "ready", version: "1.1.0.1" } }, { order: "awaiting_payment" }] as Change[]) {
    const box = premiumBox(status({ ...asked, ...change }));
    assert.equal(box.title, "Premium is stopped");
    assert.equal(box.text[0], words);
    assert.equal(box.text[1], "The free functions, running strategies and open positions go on. Your strategies, results and trained models stay.");
    assert.deepEqual(box.buttons.map((b) => b.label), ["Open my account", "Check now"]);
    assert.doesNotMatch([box.title, ...box.text].join(" "), /by itself|14 days|Get Premium|licence has ended/i);
  }
  for (const reason of ["refunded", "revoked"]) {
    assert.equal(premiumBox(status({ licence: { state: "ended", reason } })).title, "Your licence has ended");
  }
});

test("connected while a refund is asked for: the connect page says so and offers no payment", async () => {
  const asked = status({ connection: CONNECTED, licence: { state: "ended", reason: "refund_requested" } });
  const result = await waitForConnection(asked, async () => asked, () => {}, async () => {}, () => 0);
  assert.deepEqual(result, {
    kind: "connected",
    pay: false,
    note: "You asked for a refund. Premium is stopped. If you want to keep it, press Keep Premium in your account on zevs.app.",
  });
});

test("Premium runs but there is no licence at all: paused, with a way to connect", () => {
  for (const connection of [{}, CONNECTED]) {
    const box = premiumBox(status({ connection, package: { state: "active", version: "1.1.0.1" } }));
    assert.equal(box.title, "Premium is paused");
    assert.deepEqual(box.text, ["There is no valid licence on this computer. Your strategies and positions run on as before."]);
    assert.deepEqual(box.buttons.map((b) => [b.action, b.label, !!b.primary]), [
      ["connect", "Connect this computer", true],
      ["check", "Check now", false],
    ]);
  }
});

test("Premium runs without a licence and a payment is being confirmed: the payment is shown, not the paused box", () => {
  const active = { state: "active" as const, version: "1.1.0.1" };
  const orders = [["confirming", "We see your payment"], ["review", "We are looking at your payment"]] as const;
  for (const [order, title] of orders) {
    assert.equal(premiumBox(status({ connection: CONNECTED, order, package: active })).title, title);
  }
  for (const order of ["none", "awaiting_payment"] as const) {
    assert.equal(premiumBox(status({ connection: CONNECTED, order, package: active })).title, "Premium is paused");
  }
});

test("Please connect again names a date only while it is to come", () => {
  const until = (valid_until: number | null, now: number) =>
    premiumBox(status({ licence: { state: "reconnect", valid_until } }), false, now).text[0]!;
  assert.match(until(AT + DAY, AT), /Premium works until 28 December 2026\.$/);
  for (const text of [until(AT - DAY, AT), until(AT, AT), until(null, AT)]) {
    assert.doesNotMatch(text, /works until/);
    assert.match(text, /Premium is paused until then\.$/);
  }
});

test("the texts with blanks are filled", () => {
  assert.deepEqual(premiumBox(status({ package: { state: "downloading", done: 3.1 * 1048576, total: 9.6 * 1048576 } })).text, ["3.1 of 9.6 MB"]);
  assert.equal(
    premiumBox(status({ licence: PAID, package: { state: "active", version: "1.1.0.1" } })).text[0],
    "Version 1.1.0.1. Licence renewed on 27 December 2026.",
  );
  assert.match(premiumBox(status({ package: { state: "rolled_back", to: "previous" } })).text[0]!, /went back to the version before\./);
  assert.doesNotMatch(premiumBox(status({ licence: { state: "reconnect" } })).text[0]!, /works until/);
  const reconnect = status({ licence: { state: "reconnect", valid_until: AT } });
  assert.match(premiumBox(reconnect, false, AT - DAY).text[0]!, /Premium works until 27 December 2026\./);
  assert.equal(reasonText("disk_full", { n: 260, m: 90 }), "There is not enough space. Zevs needs 260 MB, and 90 MB are free.");
  assert.equal(reasonText("format"), "Error format.");
});

test("a wrong clock: the line above the box, and paused never says to connect", () => {
  const off = status({ clock_off_seconds: -3 * DAY, licence: { state: "paused" } });
  assert.equal(
    clockLine(off),
    "The clock of this computer is wrong by 3 days. Set the date and time, then press Check now. Premium is paused until then.",
  );
  assert.doesNotMatch(premiumBox(off).text[0]!, /internet/);
  assert.match(premiumBox(status({ licence: { state: "paused" } })).text[0]!, /Connect to the internet and press Check now\./);
  assert.equal(clockLine(status()), null);
});

test("the yellow line comes 3 days before the end", () => {
  const s = status({ licence: PAID });
  assert.equal(internetLine(s, AT + 10 * DAY), null);
  assert.equal(internetLine(s, AT + 11 * DAY), "Premium needs the internet until 10 January 2027.");
});

test("the question before a restart, only while a strategy runs", () => {
  assert.equal(restartQuestion(status()), null);
  const two = restartQuestion(status({ running: [{ name: "A", real_money: true }, { name: "B", real_money: false }] }))!;
  assert.equal(two.title, "Restart Zevs now?");
  assert.equal(two.lines[0], "2 strategies are running: A, B. One of them uses real money.");
  assert.equal(two.lines.length, 4);
  const search = restartQuestion(status({ running: [{ name: "A", real_money: false }], autopilot_running: 1 }))!;
  assert.equal(search.lines[0], "1 strategy is running: A.");
  assert.equal(search.lines[1], "It keeps running during the restart. Its stop loss and take profit keep working.");
  assert.equal(search.lines[2], "For about 20 seconds you cannot open Zevs, stop the strategy or use the kill switch.");
  assert.match(two.lines[1]!, /^They keep running/);
  assert.equal(search.lines.at(-1), "An AutoPilot search is running. You can resume it afterwards.");
});

function memory(): Store & { values: Map<string, string> } {
  const values = new Map<string, string>();
  return {
    values,
    getItem: (k) => values.get(k) ?? null,
    setItem: (k, v) => void values.set(k, v),
    removeItem: (k) => void values.delete(k),
  };
}

test("the part after # is read strictly and waits at most 10 minutes", () => {
  const pending = { code: "CONN-01ABC-DEFGH-JKMNP-QRSTV", state: "abc_DEF-123" };
  assert.deepEqual(parseFragment(`#code=${pending.code}&state=${pending.state}`), pending);
  for (const bad of ["", "#code=CONN", "#state=a", "#code=a%20b&state=c", `#code=${"A".repeat(65)}&state=a`]) {
    assert.equal(parseFragment(bad), null, bad);
  }
  const store = memory();
  assert.equal(afterLogin(store, AT), "/strategies");
  keepPending(store, pending, AT);
  assert.equal(afterLogin(store, AT + 599), CONNECT_PATH);
  assert.deepEqual(readPending(store, AT + 599), pending);
  assert.equal(readPending(store, AT + 600), null);
  assert.equal(store.values.size, 0);
  store.setItem(PENDING_KEY, "not json");
  assert.equal(readPending(store, AT), null);
});

test("somebody who has paid is never sent to the payment page", () => {
  assert.equal(goesToPayment(status()), true);
  assert.equal(goesToPayment(status({ order: "awaiting_payment" })), true);
  for (const change of [{ order: "confirming" }, { order: "review" }, { licence: PAID }, { connection: { error: "licence_refused" } }] as Change[]) {
    assert.equal(goesToPayment(status(change)), false, JSON.stringify(change));
  }
  // the shop says active and Zevs refused the lease: no "Waiting for your payment"
  const box = premiumBox(status({ connection: { ...CONNECTED, error: "licence_refused" } }));
  assert.equal(box.title, "Zevs could not check your licence");
  assert.match(box.text[0]!, /Do not pay again\./);
  assert.deepEqual(box.buttons.map((b) => b.label), ["Check now", "Get help"]);
  assert.equal(box.text.length, 1);
});

test("what did not work is shown: the connection error and the parts that stopped", () => {
  const texts: [string, RegExp][] = [
    ["code_invalid", /This code does not work\./],
    ["move_limit", /The next move is possible on 27 December 2026\./],
    ["limited", /zevs\.app is busy\./],
    ["busy", /zevs\.app is busy\./],
    ["network", /could not be reached\. Check your internet connection/],
    ["too_slow", /could not be reached/],
    ["server_error", /could not be reached/],
    ["bad_answer", /could not be reached/],
    ["tls", /company proxy or a virus scanner/],
    ["wrong_time", /The clock of this computer is wrong\./],
    ["agent_busy", /Nothing was changed\./],
    ["something_new", /Something went wrong \(error something_new\)\./],
  ];
  for (const [error, wanted] of texts) {
    const box = premiumBox(status({ connection: { error, next_at: AT } }));
    assert.match(box.text[0]!, wanted, error);
    assert.equal(box.title, "Get Premium", error);
  }
  assert.equal(connectionError(status()), "");
  assert.equal(connectionError(status({ connection: { error: "state_unknown" } })), REFUSED);
  const down = premiumBox(status({ licence: PAID, package: { state: "active", parts_down: ["lab", "tools"] } }));
  assert.deepEqual(down.text.slice(0, 2), [
    "Kronos AI-LAB did not start. Everything else works.",
    "The web search of AutoPilot did not start. Everything else works.",
  ]);
});

test("while Zevs tries the code again the connect page waits and then says what happened", async () => {
  const trying = status({ connection: { error: "network", trying_again: true } });
  const done = status({ connection: CONNECTED });
  async function run(answers: (PremiumStatus | null)[], first: PremiumStatus | null = trying) {
    let clock = 0;
    let asked = 0;
    const shown: ConnectResult[] = [];
    const read = async () => {
      const answer = answers[Math.min(asked++, answers.length - 1)];
      if (!answer) throw new Error("this one request failed");
      return answer;
    };
    const sleep = async (ms: number) => void (clock += ms);
    const result = await waitForConnection(first, read, (r) => shown.push(r), sleep, () => clock);
    return { result, shown, asked, clock };
  }
  const good = await run([trying, null, done]);
  assert.deepEqual(good.result, { kind: "connected", pay: true });
  assert.equal(good.asked, 3);
  assert.equal(good.clock, 6000);
  assert.match((good.shown[0] as { text: string }).text, /Zevs tries again by itself for about one minute\./);
  const lost = await run([status({ connection: { error: "network" } })]);
  assert.equal(lost.result.kind, "failed");
  assert.doesNotMatch((lost.result as { text: string }).text, /by itself/);
  const nothing = await run([status()]);
  assert.deepEqual(nothing.result, { kind: "failed", text: NOT_CONNECTED });
  const silent = await run([trying, status({ agent: "silent" })]);
  assert.match((silent.result as { text: string }).text, /licence service does not answer/);
  const late = await run([null, done], null);
  assert.deepEqual(late.result, { kind: "connected", pay: true });
  const never = await run([null], null);
  assert.equal(never.clock, WAIT_AT_MOST_MS);
  assert.match((never.result as { text: string }).text, /licence service does not answer/);
  const endless = await run([trying]);
  assert.equal(endless.clock, WAIT_AT_MOST_MS);
  assert.doesNotMatch((endless.result as { text: string }).text, /by itself/);
});

test("a refused lease while Premium works names the date and no button", () => {
  for (const state of ["active", "offline"] as const) {
    const s = status({ licence: { ...PAID, state }, connection: { error: "licence_refused" }, package: { state: "active" } });
    assert.ok(premiumBox(s).text.some((line) => /could not renew the licence\. Premium works until 10 January 2027\./.test(line)), state);
    assert.ok(premiumBox(s).text.every((line) => !line.includes("Check now")), state);
  }
});

test("a click that changed nothing and a damaged version are told", () => {
  assert.match(connectionError({ connection: { error: "state_changed" } }), /nothing was restarted/);
  assert.match(connectionError({ connection: { error: "fetching_first" } }), /good copy first/);
  assert.match(connectionError({ connection: { error: "agent_slow" } }), /still working/);
  const box = premiumBox(status({ licence: PAID, package: { state: "rolled_back", to: "free", repairing: true } }));
  assert.match(box.text.join(" "), /damaged on this computer/);
  assert.doesNotMatch(premiumBox(status({ package: { state: "rolled_back" } })).text.join(" "), /damaged/);
});

test("with an active licence no box asks for a payment", () => {
  const licences: PremiumStatus["licence"]["state"][] = ["none", "active", "offline", "paused", "ended", "moved", "reconnect"];
  const packages: PremiumStatus["package"]["state"][] = ["none", "downloading", "checking", "ready", "starting", "active", "failed", "rolled_back", "waiting_for_version"];
  const connections: PremiumStatus["connection"]["state"][] = ["none", "waiting", "connected"];
  const orders: PremiumStatus["order"][] = ["none", "awaiting_payment", "confirming", "review"];
  const asks = (s: PremiumStatus) => {
    const box = premiumBox(s);
    return box.buttons.some((b) => b.action === "pay") || /waiting for your payment/i.test([box.title, ...box.text].join(" "));
  };
  let seen = 0;
  for (const licence of licences)
    for (const pack of packages)
      for (const connection of connections)
        for (const order of orders)
          for (const agent of ["ok", "silent"] as const)
            for (const error of ["", "network", "licence_refused"]) {
              const s = status({ agent, order, licence: { ...PAID, state: licence }, package: { state: pack }, connection: { ...CONNECTED, state: connection, error } });
              if (licence === "active") {
                assert.equal(asks(s), false, JSON.stringify([licence, pack, connection, order, agent, error]));
              } else if (asks(s)) {
                seen += 1;
              }
            }
  // the test can see a payment box at all
  assert.ok(seen > 0);
});

test("the page asks often only while something is going on", () => {
  assert.equal(pollMs(null), FAST_POLL_MS);
  for (const change of [{ connection: { state: "waiting" } }, { connection: { trying_again: true } }, { package: { state: "downloading" } }, { package: { state: "checking" } }, { package: { state: "starting" } }, { package: { state: "rolled_back", repairing: true } }] as Change[])
    assert.equal(pollMs(status(change)), FAST_POLL_MS, JSON.stringify(change));
  assert.equal(pollMs(status({ connection: CONNECTED })), PAYMENT_POLL_MS);
  for (const change of [{}, { licence: PAID, connection: CONNECTED, package: { state: "active" } }, { licence: { state: "ended", reason: "refund_requested" }, connection: CONNECTED }] as Change[])
    assert.equal(pollMs(status(change)), IDLE_POLL_MS, JSON.stringify(change));
});

const pack = (state: PremiumStatus["package"]["state"] | null) => (state === null ? null : { state });
const reloads = (before: PremiumStatus["package"]["state"] | null, now: PremiumStatus["package"]["state"]) => needsReload(pack(before), { state: now });

test("a remove seen from a page that showed Premium on, once", () => {
  assert.equal(removedUnderThePage({ state: "active" }, { state: "ready", removed: true }), true);
  assert.equal(removedUnderThePage({ state: "active", removed: true }, { state: "active", removed: true }), false);
  assert.equal(removedUnderThePage({ state: "ready" }, { state: "ready", removed: true }), true);
  assert.equal(removedUnderThePage(null, { state: "ready", removed: true }), false);
});

test("the page is loaded again after a restart and when Premium has gone", () => {
  assert.equal(reloads("starting", "active"), true);
  assert.equal(reloads("starting", "rolled_back"), true);
  assert.equal(reloads("active", "none"), true);
  for (const [before, now] of [[null, "active"], ["starting", "starting"], ["ready", "starting"], ["active", "ready"], ["none", "none"]] as const)
    assert.equal(reloads(before, now), false, `${before} ${now}`);
});

test("a refused click has words for people", () => {
  assert.equal(refusedText("agent_silent", "x"), SILENT);
  // not the words of a busy zevs.app: the lab is busy with a deployment
  assert.equal(refusedText("busy", "A deployment is being started or stopped. Try again."), "A deployment is being started or stopped. Try again.");
  assert.equal(refusedText("state_changed", "x"), connectionError({ connection: { error: "state_changed" } }));
});

test("removing Premium says what goes, what a trained model means and the restart question", () => {
  const quiet = removeQuestion({ running: [], autopilot_running: 0 });
  assert.equal(quiet.title, "Remove Premium?");
  assert.deepEqual(quiet.lines, ["Zevs goes back to the free version. Your runs, forks and settings stay on this computer."]);
  const busy = removeQuestion({ running: [{ name: "Trend", real_money: true, trained_model: true }, { name: "Range", real_money: false }], autopilot_running: 0 });
  assert.equal(busy.lines[1], "Trend uses a model you trained. It keeps running and you can stop it. You cannot change, test or deploy it again without Premium.");
  assert.equal(busy.lines[2], "2 strategies are running: Trend, Range. One of them uses real money.");
  assert.equal(busy.lines.filter((l) => l.includes("uses a model")).length, 1);
});

test("the yellow line is kept for the next page and never shows while a refund is asked", () => {
  const soon = status({ licence: { state: "offline", valid_until: AT + 2 * DAY } });
  assert.match(storedLine(lineState(soon), AT)!, /^Premium needs the internet until /);
  assert.equal(storedLine(lineState(status({ licence: { state: "ended", reason: "refund_requested", valid_until: AT + 2 * DAY } })), AT), null);
  for (const text of [null, "", "not json", "null"]) assert.equal(storedLine(text, AT), null);
});

test("after a remove Premium is not offered as a new version, and it is not removed twice", () => {
  const removed = premiumBox(status({ licence: PAID, package: { state: "ready", version: "1.1.0.1", removed: true } }));
  assert.equal(removed.title, "Premium is removed");
  assert.deepEqual(removed.text, ["Zevs runs as the free version. Your licence stays."]);
  assert.deepEqual(removed.buttons.map((b) => [b.action, b.label]), [["restart", "Turn Premium on again"]]);
  const away = premiumBox(status({ licence: { state: "moved", reason: "disconnected" }, package: { removed: true } }));
  assert.deepEqual(away.buttons.map((b) => b.action), ["connect"]);
});

test("the remove question has no line about a new version, and says what becomes of AutoPilot", () => {
  const one = [{ id: "d1", name: "Trend", real_money: true }];
  const lines = removeQuestion({ running: one, autopilot_running: 1 }).lines.join(" ");
  assert.doesNotMatch(lines, /new version|You can resume it afterwards/);
  assert.match(lines, /It uses real money\./);
  assert.match(lines, /It stops\. You can resume it when Premium is on again\./);
  assert.match(removeQuestion({ running: [], autopilot_running: 1 }).lines.join(" "), /AutoPilot search is running/);
});

test("a Zevs that does not answer is not blamed on zevs.app", () => {
  for (const code of ["network", "network_error", "http_502", "http_503"]) assert.match(refusedText(code, "x"), /^Zevs does not answer/);
  assert.doesNotMatch(refusedText("http_404", "x"), /^Zevs does not answer/);
});

test("a wrong code while waiting names a button that is there", () => {
  const waiting = premiumBox(status({ connection: { state: "waiting", error: "code_invalid" } }));
  assert.match(waiting.text[0], /Press Open the page again to get a new one\./);
  assert.match(connectionError(status({ connection: { error: "code_invalid" } })), /Press Get Premium/);
});

test("a blocked tab, the quick asking while Premium is fetched, a reload from another tab, an old date", () => {
  assert.match(premiumBox(status({ connection: { state: "waiting" } }), true).text[0], /^Press Open the page again\./);
  assert.equal(pollMs(status({ licence: PAID, connection: CONNECTED })), FAST_POLL_MS);
  assert.equal(reloads("ready", "active"), true);
  assert.equal(reloads(null, "active"), false);
  assert.equal(reloads("active", "active"), false);
  assert.equal(internetLine({ licence: { ...status().licence, state: "offline", valid_until: AT - 1 } }, AT), null);
});

test("a question is good only for the list it showed", () => {
  const a = { id: "d1", name: "A", real_money: false };
  const b = { id: "d2", name: "B", real_money: false };
  const of = (running: PremiumStatus["running"], autopilot_running = 0) => ({ running, autopilot_running });
  assert.equal(sameRunning(of([a, b]), of([b, a])), true);
  assert.equal(sameRunning(of([a]), of([a, b])), false);
  assert.equal(sameRunning(of([a]), of([{ ...a, real_money: true }])), false);
  assert.equal(sameRunning(of([a]), of([a], 1)), false);
});
