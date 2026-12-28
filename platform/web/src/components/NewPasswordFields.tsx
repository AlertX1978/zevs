"use client";

import { useState } from "react";
import { PASSWORD_MAX, PASSWORD_MIN } from "@/lib/sign-in";
import { Field } from "@/components/ui";

/** A new password, typed twice, with one button that shows both. */
export function NewPasswordFields({
  first,
  second,
  onFirst,
  onSecond,
  disabled,
  autoFocus,
}: {
  first: string;
  second: string;
  onFirst: (v: string) => void;
  onSecond: (v: string) => void;
  disabled?: boolean;
  autoFocus?: boolean;
}) {
  const [shown, setShown] = useState(false);
  const input = (value: string, onChange: (v: string) => void, focus?: boolean) => (
    <input
      className="input"
      type={shown ? "text" : "password"}
      autoComplete="new-password"
      autoCapitalize="off"
      autoCorrect="off"
      spellCheck={false}
      autoFocus={focus}
      maxLength={PASSWORD_MAX * 2}
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      required
    />
  );
  return (
    <>
      <Field label="New password" hint={`At least ${PASSWORD_MIN} characters.`}>
        {input(first, onFirst, autoFocus)}
      </Field>
      <Field label="The same again">{input(second, onSecond)}</Field>
      <button type="button" className="btn sm" aria-pressed={shown} onClick={() => setShown(!shown)}>
        {shown ? "Hide password" : "Show password"}
      </button>
    </>
  );
}
