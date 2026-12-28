// The helpers of the sign-in pages. Run with `npm test`.

import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "./api.ts";
import { newPasswordProblem, offerOwnPassword, onceValue, ownPasswordOffered, qrPath, recoveryFileText, signInError } from "./sign-in.ts";

test("only a whole #once=<value> is a first link", () => {
  assert.equal(onceValue("#once=abc-DEF_123"), "abc-DEF_123");
  for (const bad of ["", "#once=", "#once=a b", "#once=a&x=1", "#twice=a", "once=a", `#once=${"a".repeat(129)}`]) {
    assert.equal(onceValue(bad), null, bad);
  }
});

test("a new password is 10 to 256 characters and typed twice", () => {
  assert.match(newPasswordProblem("123456789", "123456789")!, /At least 10/);
  assert.equal(newPasswordProblem("1234567890", "1234567890"), null);
  assert.match(newPasswordProblem("1234567890", "1234567891")!, /differ/);
  assert.equal(newPasswordProblem("x".repeat(256), "x".repeat(256)), null);
  assert.match(newPasswordProblem("x".repeat(257), "x".repeat(257))!, /At most 256/);
  // characters, not code units: ten emoji are ten
  assert.equal(newPasswordProblem("\u{1F511}".repeat(10), "\u{1F511}".repeat(10)), null);
});

test("the sentences of a failed sign-in", () => {
  assert.equal(signInError(new ApiError(401, "invalid_credentials", "invalid password")), "Wrong password.");
  assert.equal(signInError(new ApiError(429, "rate_limited", "x", {}, 12)), "Too many failed attempts. Try again in 12 s.");
  assert.match(signInError(new ApiError(403, "invalid_code", "The code was not accepted.", { now: 0 })), /^The code was not accepted\. This computer says /);
  assert.equal(signInError(new ApiError(503, "sign_in_damaged", "Sign-in is locked.")), "Sign-in is locked.");
  assert.equal(signInError(new Error("secret")), "Sign-in failed.");
});

test("the offer of an own password is kept in memory", () => {
  assert.equal(ownPasswordOffered(), false);
  offerOwnPassword(true);
  assert.equal(ownPasswordOffered(), true);
  offerOwnPassword(false);
});

test("the QR picture has one square per dark module and an empty border", () => {
  assert.deepEqual(qrPath(["10", "01"]), { d: "M4 4h1v1h-1zM5 5h1v1h-1z", size: 10 });
});

test("the recovery file holds every code on its own line", () => {
  const lines = recoveryFileText(["aaaa-bbbb", "cccc-dddd"]).split("\n");
  assert.ok(lines.includes("aaaa-bbbb") && lines.includes("cccc-dddd"));
});
