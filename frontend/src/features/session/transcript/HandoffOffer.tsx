import { useState } from "react";
import type { AgentKind, Effort } from "../../../api";
import { agentName } from "../../../lib/format";

interface HandoffOfferProps {
  agent: AgentKind;
  model: string | null;
  active: boolean;
  effort: Effort | null;
  onAccept: (agent: AgentKind, model: string | null, effort: Effort | null) => Promise<void>;
}

export function HandoffOffer({ agent, model, effort, active, onAccept }: HandoffOfferProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const name = `${agentName(agent)}${model ? ` (${model})` : ""}`;
  return (
    <div className="row notice warning handoff-offer">
      <span>Next in the handoff chain: {name}.</span>
      {active && (
        <button
          type="button"
          className="button primary"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            setError(null);
            try {
              await onAccept(agent, model, effort);
            } catch (e) {
              setError(e instanceof Error ? e.message : String(e));
              setBusy(false);
            }
          }}
        >
          Hand off to {name}
        </button>
      )}
      {error && <span className="muted">{error}</span>}
    </div>
  );
}
