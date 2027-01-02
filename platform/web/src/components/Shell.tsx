"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { StatusProvider, useAuth, usePlatformStatus, useRequireAuth } from "./Providers";
import { BrandMark, Spinner } from "./ui";
import { ResizablePanel, useResizablePanel } from "./ResizablePanel";
import { fmtAge } from "@/lib/format";
import { isSettingsUnreadable, modeBannerInfo } from "@/lib/settings";
import { activeAll, twoNodeState } from "@/lib/two-nodes";
import { useToast } from "./Providers";
import { NAV, navNumber } from "@/lib/nav";
import { CONNECT_PATH } from "@/lib/premium";
import { UpdateLine } from "./UpdateLine";
import { PremiumLine } from "./PremiumLine";

/** Always shows the ACTIVE mode (GET /api/settings) plus the deployment details when one is active. */
function EnvBanner() {
  const { deployments, settings, settingsError, switchStalled, ready } = usePlatformStatus();
  // Patch D62b: with a second node the list holds the deployments of both nodes; the mainnet node is marked in the strip
  const two = twoNodeState(deployments, settings);
  const list = two.twoNodes ? activeAll(deployments) : (deployments?.active ?? (deployments?.current ? [deployments.current] : []));
  const cur = two.twoNodes ? (list[0] ?? null) : (deployments?.current ?? null);
  const info = settings ? modeBannerInfo(settings.mode, switchStalled) : null;
  const mainnetDown = two.twoNodes && !two.running && two.activeCount > 0;
  const unreadable = isSettingsUnreadable(settingsError);
  const stray = deployments?.unlisted?.some((u) => u.node === "mainnet") ? " and a strategy that is not in the list" : "";
  if (!info && !ready) return null;
  const nodeDown = deployments ? deployments.node.available === false : settings ? !settings.mode.node_available : false;
  if (!info && !cur && !nodeDown && !unreadable) return null;

  const pausedCount = list.filter((d) => d.paused_restart || d.node_state === "paused_restart").length;
  const paused = pausedCount > 0 || (!!cur && deployments?.node.deployment?.state === "paused_restart");
  const tone = two.activeCount > 0 ? "mainnet" : (info?.tone ?? cur?.environment ?? "demo");
  return (
    <div className={`env-banner ${tone}${info?.switching || info?.stalled || info?.needsChoice ? " switching" : ""}`} role="status">
      <strong style={{ letterSpacing: "0.12em" }}>{info ? (info.tone === "mainnet" && !info.switching ? "⚠ " : "") + info.label : cur ? cur.environment.toUpperCase() : ""}</strong>
      {info && <span>{info.sub}</span>}
      {cur && list.length === 1 && (
        <span>
          {cur.strategy_name} v{cur.strategy_version} · {cur.instrument_id}
        </span>
      )}
      {cur && list.length === 1 && (
        <span>{cur.flatten_only ? "FLATTEN-ONLY" : cur.dry_run ? "DRY-RUN (orders disabled)" : cur.places_orders ? "ORDERS ENABLED" : "no orders (log-only)"}</span>
      )}
      {list.length > 1 && (
        <span data-testid="banner-deployments">
          {list.length} deployments · {list.map((d) => d.instrument_id.split("-")[0]).join(", ")} · {list.filter((d) => d.places_orders && !d.dry_run && !d.flatten_only).length} with ORDERS ENABLED
        </span>
      )}
      {two.twoNodes && two.running && !two.dataOnly && (
        <strong className="badge env-mainnet" data-testid="mainnet-indicator" style={stray ? { height: "auto", whiteSpace: "normal" } : undefined} title="The mainnet node is running and trades real money">
          MAINNET NODE RUNNING · {two.activeCount} deployment{two.activeCount === 1 ? "" : "s"}
          {stray}
        </strong>
      )}
      {two.twoNodes && two.running && two.dataOnly && two.activeCount === 0 && (
        <span className="badge" data-testid="mainnet-data-only-indicator" title="The mainnet node is started and only reads market data: Real-money trading is off or no mainnet keys are saved">
          MAINNET NODE: DATA ONLY
        </span>
      )}
      {two.twoNodes && two.running && two.dataOnly && two.activeCount > 0 && (
        <strong className="badge env-mainnet" data-testid="mainnet-indicator" style={stray ? { height: "auto", whiteSpace: "normal" } : undefined} title="The mainnet node runs deployments but cannot trade: Real-money trading is off or no mainnet keys are saved">
          MAINNET NODE RUNNING · {two.activeCount} deployment{two.activeCount === 1 ? "" : "s"}
          {stray}
        </strong>
      )}
      {mainnetDown && (
        <span data-testid="mainnet-down">
          <span className="dot warn" /> The mainnet node is not publishing status: its {two.activeCount} deployment{two.activeCount === 1 ? "" : "s"} cannot be seen.
        </span>
      )}
      {paused && <strong>{list.length > 1 ? `${pausedCount} PAUSED AFTER RESTART — resume each one individually` : "PAUSED AFTER RESTART — resume required"}</strong>}
      {unreadable && (
        <strong>settings.json is unreadable: the node runs in Demo (paper) mode until it is reset in Settings</strong>
      )}
      {nodeDown && (
        <span>
          <span className="dot warn" /> Trading node is not publishing status — deployments are disabled until it is back.
        </span>
      )}
      <span className="sp" />
      <Link href="/settings">{info?.needsChoice ? "Choose the mode →" : unreadable ? "Repair in Settings →" : "Settings →"}</Link>
      {cur && <Link href="/deploy">{list.length > 1 ? "Manage deployments →" : "Manage deployment →"}</Link>}
    </div>
  );
}

type DotState = "ok" | "bad" | "warn" | undefined;

function HealthBlock() {
  const { health, settings } = usePlatformStatus();
  const c = health?.components;
  const row = (label: string, state: DotState, detail?: string, tip?: string) => (
    <>
      <span>{label}</span>
      <span className="row gap-4" title={tip ?? detail}>
        <span className={`dot ${state ?? ""}`} role="img" aria-label={`${label}: ${state === "ok" ? "ok" : state === "bad" ? "problem" : state === "warn" ? "warning" : "unknown"}`} />
        <span className="dim mono" style={{ fontSize: 10.5 }}>
          {detail ?? ""}
        </span>
      </span>
    </>
  );
  const engine = health?.engine;
  const engineVersion = engine?.version ?? c?.node?.engine_version ?? null;
  const mismatchTip = engine?.mismatch
    ? `node and API run different NautilusTrader versions (node ${engine.node ?? "?"}, API ${engine.platform_api ?? "?"})`
    : undefined;
  const nodeDetail = settings?.mode.running ?? (c?.node?.age_seconds !== undefined ? fmtAge(c.node.age_seconds) : "");
  return (
    <div className="health" aria-label="Platform health">
      {row("Lab", health ? (health.status === "ok" ? "ok" : "bad") : undefined, health ? health.version : "")}
      {row("Engine", engine?.mismatch ? "warn" : engineVersion ? "ok" : undefined, engineVersion ?? "", mismatchTip ?? (engineVersion ? `NautilusTrader ${engineVersion}` : undefined))}
      {engine?.mismatch && (
        <span className="health-warn" role="alert">
          ⚠ node {engine.node ?? "?"} ≠ API {engine.platform_api ?? "?"}
        </span>
      )}
      {row("Node", c?.node ? (c.node.ok ? "ok" : "bad") : undefined, nodeDetail, c?.node?.age_seconds !== undefined ? `last status ${fmtAge(c.node.age_seconds)}` : undefined)}
      {row("Backtester", c?.backtester ? (c.backtester.ok ? "ok" : "bad") : undefined, c?.backtester?.age_seconds !== undefined ? fmtAge(c.backtester.age_seconds) : "")}
    </div>
  );
}

function Frame({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { logout } = useAuth();
  const toast = useToast();
  const rail = useResizablePanel("shell.rail", { def: 212, min: 180, maxPx: 360 });
  // narrow window: the side menu is a bar and the pages are behind "Menu" (globals.css). Open for this page only, so
  // that going to another page closes it
  const [openOn, setOpenOn] = useState<string | null>(null);
  if (openOn !== null && openOn !== pathname) setOpenOn(null); // left by another link or the back button
  const menuOpen = openOn === pathname;
  const menuButton = useRef<HTMLButtonElement>(null);
  const onMenuKey = (e: KeyboardEvent) => {
    if (e.key !== "Escape" || !menuOpen) return;
    setOpenOn(null);
    menuButton.current?.focus();
  };
  return (
    <div className="app" style={{ ["--rail-w" as string]: `${rail.width}px` }}>
      <div className="banner-slot">
        <EnvBanner />
        <UpdateLine />
        <PremiumLine />
      </div>
      <ResizablePanel panel={rail} edge="right" label="navigation sidebar">
      <aside className={`rail${menuOpen ? " open" : ""}`} onKeyDown={onMenuKey}>
        <div className="brand">
          <BrandMark />
          <div>
            <div className="brand-name">ZEVS</div>
            <div className="brand-sub">STRATEGY LAB AND TRADER</div>
          </div>
        </div>
        <button ref={menuButton} type="button" className="btn menu-button" aria-expanded={menuOpen} aria-controls="main-nav" onClick={() => setOpenOn(menuOpen ? null : pathname)}>
          <span aria-hidden="true">{menuOpen ? "✕" : "☰"}</span> Menu
        </button>
        <nav className="nav" id="main-nav" aria-label="Main">
          {NAV.map((n) => (
            <Link key={n.href} href={n.href} onClick={() => setOpenOn(null)} className={pathname === n.href || pathname.startsWith(n.href + "/") ? "active" : ""}>
              <span className="idx">{navNumber(n.href)}</span>
              {n.label}
            </Link>
          ))}
        </nav>
        <div className="rail-foot">
          <HealthBlock />
          <button
            className="btn sm"
            onClick={() => logout().catch((e) => toast.error(e, "Logout failed"))}
          >
            Sign out
          </button>
        </div>
      </aside>
      </ResizablePanel>
      <main className="main" id="main">
        {children}
      </main>
    </div>
  );
}

export function Shell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const welcome = pathname === "/welcome" || pathname === "/welcome/";
  // /welcome is opened by a one-time link, before anybody is signed in
  const status = useRequireAuth(welcome);
  // the connect page has no frame either, and it shows while the session is not known yet
  if (welcome || pathname === "/login" || pathname === "/login/" || pathname === CONNECT_PATH || pathname === `${CONNECT_PATH}/`) {
    return <>{children}</>;
  }
  if (status !== "authed") {
    return (
      <div className="login-wrap">
        <Spinner label="Checking session…" />
      </div>
    );
  }
  return (
    <StatusProvider>
      <Frame>{children}</Frame>
    </StatusProvider>
  );
}
