import type { FormEvent, ReactNode } from "react";
import { BrandMark } from "@/components/ui";

/** The frame of the pages before the application: sign-in and the first password. */
export function LoginCard({ onSubmit, children }: { onSubmit: (e: FormEvent) => void; children: ReactNode }) {
  return (
    <div className="login-wrap">
      <form className="login-card col gap-16" onSubmit={onSubmit}>
        <div className="row gap-12">
          <BrandMark size={44} />
          <div>
            <div className="brand-name" style={{ fontSize: 22 }}>
              ZEVS
            </div>
            <div className="brand-sub">STRATEGY LAB AND TRADER · BYBIT</div>
          </div>
        </div>
        {children}
      </form>
    </div>
  );
}
