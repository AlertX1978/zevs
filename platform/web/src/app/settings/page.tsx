"use client";

import { describeError } from "@/lib/api";
import { usePlatformStatus } from "@/components/Providers";
import { KeysCard } from "@/components/settings/KeysCard";
import { MarketDataCard } from "@/components/settings/MarketDataCard";
import { EngineCard } from "@/components/settings/EngineCard";
import { ForecastCard } from "@/components/settings/ForecastCard";
import { GateCard, ModeCard } from "@/components/settings/ModeCard";
import { PaperCard } from "@/components/settings/PaperCard";
import { RepairCard } from "@/components/settings/RepairCard";
import { SignInCard } from "@/components/settings/SignInCard";
import { StorageCard } from "@/components/settings/StorageCard";
import { UpdateCard } from "@/components/settings/UpdateCard";
import { isSettingsUnreadable } from "@/lib/settings";
import { setAllSettingsCardsOpen } from "@/lib/settings-collapse-hooks";
import { Alert, PageHead, Spinner } from "@/components/ui";

export default function SettingsPage() {
  const { settings, settingsError } = usePlatformStatus();

  return (
    <div className="page">
      <PageHead
        page="/settings"
        title="Settings"
        sub="Choose what the trading node connects to, manage the exchange API keys and the Demo paper account, and switch the deployment engine (single or multi). Keys are write-only and every sensitive change asks for your password again."
      />
      <div className="settings-stack">
        <div className="settings-bar" role="group" aria-label="All settings cards">
          <button type="button" className="btn sm" data-testid="settings-collapse-all" onClick={() => setAllSettingsCardsOpen(false)}>
            Collapse all
          </button>
          <button type="button" className="btn sm" data-testid="settings-expand-all" onClick={() => setAllSettingsCardsOpen(true)}>
            Expand all
          </button>
        </div>
        {isSettingsUnreadable(settingsError) ? (
          <RepairCard message={describeError(settingsError).message} />
        ) : !settings ? (
          settingsError ? (
            <Alert kind="bad">Could not load the settings: {describeError(settingsError).message}</Alert>
          ) : (
            <Spinner label="Loading settings…" />
          )
        ) : (
          <>
            {!settings.secrets_store.ok && (
              <Alert kind="bad">
                <b>The encrypted key store is unavailable.</b> {settings.secrets_store.error ?? "PLATFORM_SECRETS_KEY is missing or wrong in .env."} Exchange keys cannot be saved or read until this is fixed.
              </Alert>
            )}
            <ModeCard settings={settings} />
            <GateCard settings={settings} />
            <KeysCard settings={settings} />
            <PaperCard settings={settings} />
            <EngineCard settings={settings} />
            <MarketDataCard />
            <ForecastCard />
          </>
        )}
        <SignInCard />
        <StorageCard />
        <UpdateCard />
      </div>
    </div>
  );
}
