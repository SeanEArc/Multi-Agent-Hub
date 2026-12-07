import { useState } from "react";
import { PLAN_LABELS, type PlanItem, planCounts } from "../../../lib/progress";

/** The plan as it stood at the end of a turn: "Plan · 3 of 5 done", with the list on click. */
export function PlanRow({ items }: { items: PlanItem[] }) {
  const [open, setOpen] = useState(false);
  const { done, total } = planCounts(items);
  return (
    <div className="row tool">
      <button type="button" className="tool-summary" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className="tool-dot tool-done" aria-hidden="true" />
        <span className="tool-name">Plan</span>
        <span className="tool-arg">
          {done} of {total} done
        </span>
        <span className="tool-toggle" aria-hidden="true">
          {open ? "▾" : "▸"}
        </span>
      </button>
      {open && (
        <div className="tool-body">
          <PlanList items={items} />
        </div>
      )}
    </div>
  );
}

export function PlanList({ items }: { items: PlanItem[] }) {
  return (
    <ul className="plan-list">
      {items.map((item, i) => (
        <li key={i} className={`plan-item ${item.status}`}>
          <span className="plan-mark" role="img" aria-label={PLAN_LABELS[item.status] ?? item.status} />
          <span>{item.text}</span>
        </li>
      ))}
    </ul>
  );
}
