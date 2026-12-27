import { PageHead } from "@/components/ui";

const FUNCTIONS = [
  { name: "AutoPilot", text: "Searches for better versions of a strategy on its own: it changes blocks, backtests each version and keeps a record of every step." },
  { name: "Assistant", text: "An AI model that builds or edits a strategy on the canvas from a description in plain words." },
  { name: "Kronos AI-LAB", text: "Trains and evaluates your own versions of the Kronos forecast model on your market data." },
  { name: "MCP", text: "Lets an AI app of your choice read and work on your strategies and backtests through the Model Context Protocol." },
] as const;

export default function PremiumPage() {
  return (
    <div className="page">
      <PageHead page="/premium" title="Premium" sub="Premium version" />
      <div className="col gap-12" style={{ maxWidth: 720 }} data-testid="premium-page">
        <p>The Premium version adds four functions that are not part of this free version.</p>
        {FUNCTIONS.map((f) => (
          <div key={f.name}>
            <h3 style={{ margin: "0 0 4px" }}>{f.name}</h3>
            <p className="dim" style={{ margin: 0 }}>
              {f.text}
            </p>
          </div>
        ))}
        <p>
          More at{" "}
          <a href="https://zevs.app" target="_blank" rel="noreferrer">
            https://zevs.app
          </a>
        </p>
      </div>
    </div>
  );
}
