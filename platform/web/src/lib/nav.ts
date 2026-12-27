// The main navigation (Patch D74): ONE list for the side menu and for the small heading above every page title.
// A page's number is its place in this list, so a page can never show another number than the menu does.

export const NAV = [
  { href: "/strategies", label: "Strategies", word: "Library" },
  { href: "/builder", label: "Builder", word: "Canvas" },
  { href: "/backtest", label: "Backtest", word: "Simulation" },
  { href: "/data", label: "Data", word: "Market data" },
  { href: "/deploy", label: "Deploy", word: "Live trading" },
  { href: "/live", label: "Monitor", word: "Live" },
  { href: "/settings", label: "Settings", word: "Configuration" },
  { href: "/premium", label: "Premium", word: "Add-on" },
] as const;

export type NavHref = (typeof NAV)[number]["href"];

/** The page's number in the menu, two digits ("01" ... "09"). Throws for a page that is not in the menu. */
export function navNumber(href: string): string {
  const i = NAV.findIndex((n) => n.href === href);
  if (i < 0) throw new Error(`"${href}" is not in the main navigation`);
  return String(i + 1).padStart(2, "0");
}

/**
 * The text above a page title: "<number> · <word>". A page outside the menu names the page it belongs to (`href`) and may
 * give its own word (Compare belongs to Deploy, the sign-in callbacks to Settings).
 */
export function pageKicker(href: NavHref, word?: string): string {
  const entry = NAV.find((n) => n.href === href);
  if (!entry) throw new Error(`"${href}" is not in the main navigation`);
  return `${navNumber(href)} · ${word ?? entry.word}`;
}
