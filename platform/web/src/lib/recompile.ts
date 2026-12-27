// Patch D83: the Deploy wizard compiles a version of an older compiler again by itself. Every decision is made here, in pure
// functions; the page only does what they say. Nothing here (and nothing they say) ever deploys.

/** The step that was answered with the refusal: the Validate button, the silent size check of the Review step, or Deploy. */
export type Step = "validate" | "sizing" | "deploy";

/** The one refusal the wizard acts on: `409 hash_mismatch` with the number of the compiler in use. */
export interface Mismatch {
  stored: number | null;
  current: number;
  /** the version was deployed before: its stored module is kept and the new compile becomes a new version */
  deployed: boolean;
}

/** null for every other error, also the other two `hash_mismatch` refusals (they carry no `compiler_version`). */
export function olderCompiler(code: string | undefined, payload: Record<string, unknown> | undefined): Mismatch | null {
  if (code !== "hash_mismatch" || typeof payload?.compiler_version !== "number") return null;
  const stored = payload.stored_compiler_version;
  return { stored: typeof stored === "number" ? stored : null, current: payload.compiler_version, deployed: payload.deployed_before === true };
}

export type RefusalAction = "report" | "ignore" | "stop" | "recompile";

/**
 * What to do with a refused step. `stale`: the owner picked something else since the request was sent. `tried`: this click (or,
 * for the size check, this version) has had its one automatic recompile.
 */
export function onRefusal(mismatch: Mismatch | null, state: { stale: boolean; tried: boolean }): RefusalAction {
  if (!mismatch) return "report"; // not this patch's case: shown as always
  if (state.stale) return "ignore";
  return state.tried ? "stop" : "recompile";
}

/** Why the answer of the compile route cannot be used (null: it can). The route answers 200 also when nothing was saved. */
export function compileFailure(r: { ok?: boolean; persisted?: boolean; errors?: { message?: string }[] }): string | null {
  if (r.ok === false) return r.errors?.find((e) => e.message)?.message ?? "the strategy does not compile any more";
  if (r.persisted === false) return "the new compile was not saved";
  return null;
}

/** The versions a strategy keeps: `MAX_VERSIONS_PER_STRATEGY` of platform/api/db.py. */
export const MAX_VERSIONS = 200;

/**
 * Whether saving one more version from the web deletes a stored one. Mirrors `Database.add_version` (platform/api/db.py) for such a
 * save: the new number is the highest one plus 1, and every version numbered `new - 200` or lower that was never deployed is deleted,
 * without a word. `versions`: all stored numbers. `deployed`: the ones known to be deployed; any other old one counts as not deployed.
 */
export function saveWouldDelete(versions: number[], deployed: number[]): boolean {
  const cut = Math.max(0, ...versions) + 1 - MAX_VERSIONS;
  return versions.some((v) => v <= cut && !deployed.includes(v));
}

export type StopReason =
  | { kind: "full" }
  | { kind: "failed"; message: string }
  | { kind: "again" }
  | { kind: "reset"; names: string[]; to: number }
  | { kind: "coins"; to: number };

export type AfterRecompile =
  | { kind: "ignore" }
  | { kind: "stop"; reason: StopReason }
  /** `repeat`: what is asked again, once. Never "deploy": after a recompile the owner presses Deploy himself. */
  | { kind: "continue"; repeat: "validate" | "sizing" | null };

const sameCoins = (a: string[], b: string[]) => a.length === b.length && a.every((c, i) => c === b[i]);

/** `step` "button" is the Recompile button: it only selects the result, as before. */
export function afterRecompile(
  step: Step | "button",
  result: { stale: boolean; full: boolean; failure: string | null; to: number; reset: string[]; coinsBefore: string[]; coinsAfter: string[] },
): AfterRecompile {
  if (result.stale) return { kind: "ignore" };
  if (result.full) return { kind: "stop", reason: { kind: "full" } };
  if (result.failure !== null) return { kind: "stop", reason: { kind: "failed", message: result.failure } };
  if (result.reset.length > 0) return { kind: "stop", reason: { kind: "reset", names: result.reset, to: result.to } };
  if (!sameCoins(result.coinsBefore, result.coinsAfter)) return { kind: "stop", reason: { kind: "coins", to: result.to } };
  if (step === "button") return { kind: "continue", repeat: null };
  return { kind: "continue", repeat: step === "sizing" ? "sizing" : "validate" };
}

/** Why the version is refused: "older" only where the numbers say so, and never one number as both old and new. */
function storedBy(version: number, m: { stored: number | null; current: number }): string {
  if (m.stored === m.current) return `The stored code of version ${version} is not what the lab's compiler (${m.current}) makes now.`;
  if (m.stored === null) return `Version ${version} was stored by an older compiler.`;
  return `Version ${version} was stored by ${m.stored < m.current ? "an older" : "a different"} compiler (${m.stored}).`;
}

export interface CompiledNote {
  strategyId: string;
  from: number;
  to: number;
  stored: number | null;
  current: number;
}

/** The note on the Review step. It says only what is certain for any pair of compiler versions: the blocks are the same, the code is new. */
export function compiledNoteText(n: Omit<CompiledNote, "strategyId">): string {
  const saved = n.to === n.from ? "." : ` and saved as version ${n.to}; version ${n.from} stays as it was.`;
  const by = n.stored === n.current ? "" : ` with the current one (${n.current})`;
  return `${storedBy(n.from, n)} It was compiled again${by}${saved} The strategy blocks are unchanged; the generated code is new. Nothing was deployed by this. Check the summary and deploy.`;
}

const sentence = (text: string) => (/[.!?]$/.test(text) ? text : `${text}.`);

/** "It was compiled again", with the number of the new version when there is one. */
const compiled = (from: number, to: number) => `It was compiled again${to === from ? "" : ` and saved as version ${to}`}`;

/** The alert when the automatic step stopped. `version` is the one that was refused. */
export function stopText(version: number, m: Mismatch, reason: StopReason): string {
  const why =
    reason.kind === "full"
      ? `This strategy already has ${MAX_VERSIONS} versions. Saving one more can delete its oldest version that was never deployed. Press the button to do it anyway.`
      : reason.kind === "failed"
      ? `Compiling it again did not finish: ${sentence(reason.message)}`
      : reason.kind === "again"
        ? "It was already tried once, and the version is still refused."
        : reason.kind === "reset"
          ? `${compiled(version, reason.to)}, but these inputs went back to their defaults: ${reason.names.join(", ")}. Check them on the Risk limits step, then validate.`
          : `${compiled(version, reason.to)}, but the coins are not the same as before. Check them on the Target step, then validate.`;
  const now = m.stored === m.current ? "" : ` The lab now uses compiler ${m.current}.`;
  return `${storedBy(version, m)}${now} ${why} Nothing was deployed.`;
}

/** The Recompile button makes sense only while the version is not compiled again yet. */
export function offersButton(reason: StopReason): boolean {
  return reason.kind === "full" || reason.kind === "failed" || reason.kind === "again";
}
