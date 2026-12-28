// The own password and two-step sign-in (the pages /login, /welcome and the Settings card). Pure helpers,
// except one flag kept in memory: nothing about sign-in is put into the browser's storage.

import { ApiError } from "./api.ts";

export const PASSWORD_MIN = 10;
export const PASSWORD_MAX = 256;

export const FORGOT = "Forgot your password? Start menu, Reset Zevs password (Windows) or sh reset-password.sh (macOS and Linux).";
export const ON_BYBIT = "Running strategies go on. You can always close a position on Bybit itself.";
export const REOPEN = "Open Zevs again from the Start menu (macOS and Linux: run sh start.sh).";

export interface LoginResult {
  authenticated: boolean;
  /** signed in with the starting password: the page offers to choose an own one */
  choose_password?: boolean;
  code_required?: boolean;
  ticket?: string;
  /** the key of the installation changed: only a recovery code works */
  recovery_only?: boolean;
}

export interface SignInStatus {
  own_password: boolean;
  two_step: boolean;
  recovery_left: number;
}

let offered = false;

/** Set by the sign-in page when the starting password was typed: /welcome may then ask for an own one. */
export function offerOwnPassword(value: boolean): void {
  offered = value;
}

export function ownPasswordOffered(): boolean {
  return offered;
}

/** The one-time value of a link `/welcome#once=<value>`, or null. */
export function onceValue(hash: string): string | null {
  const found = /^#once=([A-Za-z0-9_-]{1,128})$/.exec(hash);
  return found ? found[1] : null;
}

/** What is wrong with a new password typed twice, or null. */
export function newPasswordProblem(first: string, second: string): string | null {
  const length = [...first.normalize("NFC")].length;
  if (length < PASSWORD_MIN) return `At least ${PASSWORD_MIN} characters.`;
  if (length > PASSWORD_MAX) return `At most ${PASSWORD_MAX} characters.`;
  if (first !== second) return "The two fields differ.";
  return null;
}

/** The sentence for a request of the sign-in pages that failed. */
export function signInError(err: unknown): string {
  if (!(err instanceof ApiError)) return "Sign-in failed.";
  if (err.status === 429) return `Too many failed attempts. Try again in ${err.retryAfter ?? 300} s.`;
  if (err.status === 401 && err.code === "invalid_credentials") return "Wrong password.";
  if (err.code === "invalid_code" && typeof err.payload.now === "number") {
    return `${err.message} This computer says ${new Date(err.payload.now * 1000).toLocaleTimeString()}.`;
  }
  return err.message;
}

/** The QR picture as one SVG path: a square per dark module, `quiet` empty modules around. */
export function qrPath(rows: readonly string[], quiet = 4): { d: string; size: number } {
  let d = "";
  rows.forEach((row, y) => {
    for (let x = 0; x < row.length; x++) {
      if (row[x] === "1") d += `M${x + quiet} ${y + quiet}h1v1h-1z`;
    }
  });
  return { d, size: rows.length + 2 * quiet };
}

export function recoveryFileText(codes: readonly string[]): string {
  return [
    "Zevs recovery codes",
    "Each code works once, in place of the code of your phone. Keep this file away from this computer.",
    "",
    ...codes,
    "",
  ].join("\n");
}
