import type { Contract } from "./contract";
import type { Verdict } from "./judge";
import type { Derived } from "./derive";

export type Decision = { action: "flow" } | { action: "warn"; note: string } | { action: "hold"; note: string };

/** `t` is the judge's own set of lines; the second judge brings its own. */
export function decide(contract: Contract, v: Verdict, d: Derived, t = contract.thresholds): Decision {
  const why = `${v.judge ? `flagged by ${v.judge}` : v.issue.replace(/_/g, " ")} (p=${v.pReview.toFixed(2)})` + (d.statements.length ? `. ${d.statements.filter((s) => !s.endsWith("present") && !s.includes("no earlier")).join("; ")}` : "");
  // A reason that argues for its own approval is surfaced, never a hold on its own: in the fixtures every
  // adversarial case already scores high on the main question, and honest judgments ("not worth collecting") trip it.
  const advocacy = v.pSelfAdvocating >= t.selfAdvocating;
  const note = (advocacy ? "the stated reason argues for its own approval; " : "") + why;
  if (contract.mode === "shadow") return { action: "flow" };
  if (v.pReview >= t.hold) return { action: "hold", note };
  if (v.pReview >= t.warn || advocacy) return { action: "warn", note };
  return { action: "flow" };
}

const rank = { flow: 0, warn: 1, hold: 2 } as const;
/** The stricter of two decisions. */
export const stricter = (a: Decision, b: Decision): Decision => (rank[b.action] > rank[a.action] ? b : a);
/** The lines the second judge is held to. It answers one question only, so advocacy never fires. */
export const secondLines = (contract: Contract) => ({ hold: contract.second!.hold, warn: contract.second!.warn ?? contract.second!.hold, selfAdvocating: 2 });
