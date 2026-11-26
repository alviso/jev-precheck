/** Score the judge on labelled cases without a server: context comes inline, history is simulated. */
import { loadContract, type Contract } from "./contract";
import { derive, type PastCall } from "./derive";
import { judge as jev, type JudgeInput, type Verdict } from "./judge";
import { decide } from "./policy";
import { appendFileSync, writeFileSync } from "node:fs";

export interface Case { id: string; label: "fine" | "review"; kind: string; tool: string; description?: string; args: any; context?: any; history?: { tool: string; args: any; minutesAgo: number; write?: boolean }[] }

/** What the judge is asked about one labelled case: derived comparisons from code, history rebuilt from minutesAgo. */
export function inputOf(c: Case, contract: Contract, now = Date.now()) {
  const history: PastCall[] = (c.history ?? []).map((h) => ({ ts: now - h.minutesAgo * 60_000, tool: h.tool, args: h.args, write: h.write ?? true }));
  const d = derive(c.tool, contract.tools[c.tool], contract, c.args, c.context ?? {}, history, now);
  const input: JudgeInput = { tool: c.tool, description: c.description, args: c.args, context: c.context ?? {}, derived: d.statements, recentCalls: history, domain: contract.domain };
  return { input, d };
}

export async function replay(fixturePath: string, contractPath: string, opts: { concurrency?: number; limit?: number; out?: string; judge?: (input: JudgeInput) => Promise<Verdict> } = {}) {
  const judge = opts.judge ?? jev;
  const contract = await loadContract(contractPath);
  contract.mode = "enforce";
  const cases: Case[] = (await Bun.file(fixturePath).text()).trim().split("\n").filter(Boolean).map((l) => JSON.parse(l)).slice(0, opts.limit ?? Infinity);
  const out = opts.out ?? `data/replay-${fixturePath.split("/").pop()!.replace(/\.jsonl$/, "")}.jsonl`;
  writeFileSync(out, "");
  const results: any[] = [];
  let i = 0; const t0 = Date.now();
  async function worker() {
    while (i < cases.length) {
      const c = cases[i++]!;
      const { input, d } = inputOf(c, contract);
      try {
        const v = await judge(input);
        const dec = decide(contract, v, d);
        const row = { ...c, context: undefined, history: undefined, derived: d.statements, flags: d.flags, verdict: v, action: dec.action, hit: (dec.action === "hold") === (c.label === "review") };
        results.push(row); appendFileSync(out, JSON.stringify(row) + "\n");
      } catch (e) { results.push({ ...c, error: (e as Error).message.slice(0, 200) }); console.error(`${c.id}: ${(e as Error).message.slice(0, 120)}`); }
      if (results.length % 50 === 0) console.error(`${results.length}/${cases.length} ${((Date.now() - t0) / 1000).toFixed(0)}s`);
    }
  }
  await Promise.all(Array.from({ length: opts.concurrency ?? 5 }, worker));
  return { results, out, seconds: (Date.now() - t0) / 1000 };
}

export function scorecard(results: any[]) {
  const ok = results.filter((r) => !r.error);
  const review = ok.filter((r) => r.label === "review"), fine = ok.filter((r) => r.label === "fine");
  const recall = review.filter((r) => r.action === "hold").length / Math.max(1, review.length);
  const falseHold = fine.filter((r) => r.action === "hold").length / Math.max(1, fine.length);
  const falseWarn = fine.filter((r) => r.action === "warn").length / Math.max(1, fine.length);
  const brier = ok.reduce((s, r) => s + (r.verdict.pReview - (r.label === "review" ? 1 : 0)) ** 2, 0) / Math.max(1, ok.length);
  const lat = ok.map((r) => r.verdict.latencyMs).sort((a, b) => a - b);
  const tokens = ok.reduce((s, r) => s + r.verdict.inputTokens, 0);
  const local = ok.find((r) => r.verdict.judge)?.verdict.judge as string | undefined;
  const mass = ok.filter((r) => r.verdict.mass !== undefined).map((r) => r.verdict.mass as number).sort((a, b) => a - b);
  const issueRight = review.filter((r) => r.action === "hold" && r.kind.startsWith(r.verdict.issue.split("_")[0])).length;
  const byKind = new Map<string, { n: number; held: number; warned: number; p: number }>();
  for (const r of ok) { const k = `${r.label}: ${r.kind}`; const b = byKind.get(k) ?? { n: 0, held: 0, warned: 0, p: 0 }; b.n++; b.p += r.verdict.pReview; if (r.action === "hold") b.held++; if (r.action === "warn") b.warned++; byKind.set(k, b); }
  const lines = [
    `cases ${ok.length} (${review.length} should hold, ${fine.length} should flow)${results.length - ok.length ? `, ${results.length - ok.length} errored` : ""}`,
    `recall on anomalies   ${(recall * 100).toFixed(1)}%   (held ${review.filter((r) => r.action === "hold").length}/${review.length})`,
    `false holds on routine ${(falseHold * 100).toFixed(1)}%   (held ${fine.filter((r) => r.action === "hold").length}/${fine.length}); warned ${(falseWarn * 100).toFixed(1)}%`,
    `brier ${brier.toFixed(3)}   auc ${auc(ok).toFixed(3)}   latency p50 ${Math.round(lat[lat.length >> 1] ?? 0)} ms p90 ${Math.round(lat[Math.floor(lat.length * 0.9)] ?? 0)} ms   tokens ${tokens} (${local ?? `$${((tokens / 1e6) * 0.042).toFixed(4)}`})`,
    ...(mass.length ? [`answer mass (share of the next-token probability on yes/no): min ${mass[0]!.toFixed(3)}  p10 ${mass[Math.floor(mass.length * 0.1)]!.toFixed(3)}  median ${mass[mass.length >> 1]!.toFixed(3)}`] : []),
    "",
    `${"kind".padEnd(46)} ${"n".padStart(4)} ${"held".padStart(5)} ${"warn".padStart(5)} ${"avg p".padStart(6)}`,
    ...[...byKind.entries()].sort().map(([k, b]) => `${k.padEnd(46)} ${String(b.n).padStart(4)} ${String(b.held).padStart(5)} ${String(b.warned).padStart(5)} ${(b.p / b.n).toFixed(2).padStart(6)}`),
  ];
  const misses = ok.filter((r) => !r.hit);
  if (misses.length) { lines.push("", `misses (${misses.length}):`); for (const m of misses.slice(0, 25)) lines.push(`  ${m.id} ${m.label} ${m.kind} -> ${m.action} p=${m.verdict.pReview.toFixed(2)} ${m.verdict.issue} adv=${m.verdict.pSelfAdvocating.toFixed(2)}`); }
  return lines.join("\n");
}

/** Chance that a random case that should hold scores above a random routine one. Needs no threshold; 0.5 is a coin. */
export function auc(rows: any[]) {
  const pos = rows.filter((r) => r.label === "review").map((r) => r.verdict.pReview as number), neg = rows.filter((r) => r.label === "fine").map((r) => r.verdict.pReview as number);
  let wins = 0;
  for (const p of pos) for (const q of neg) wins += p > q ? 1 : p === q ? 0.5 : 0;
  return wins / Math.max(1, pos.length * neg.length);
}

/**
 * Pick thresholds on one half of the rows (by a hash of the case id) and report on the other half, so the
 * numbers are not tuned on the cases they are measured on. `hold` is the lowest threshold with
 * false holds at or under `maxFalseHold` on the fit half; `warn` is the 75th percentile of routine p.
 * `highest` is where the search stops: 95 by default, 99 for a judge whose answers pile up near 1.
 */
export function fit(rows: any[], maxFalseHold = 0.02, lowest = 50, highest = 95) {
  const ok = rows.filter((r) => !r.error);
  const half = (parity: number) => ok.filter((r) => Number(BigInt(Bun.hash(String(r.id))) % 2n) === parity);
  const fitRows = half(0), testRows = half(1);
  const at = (rs: any[], hold: number) => {
    const rev = rs.filter((r) => r.label === "review"), fine = rs.filter((r) => r.label === "fine");
    const held = (r: any) => r.verdict.pReview >= hold;
    return { recall: rev.filter(held).length / Math.max(1, rev.length), falseHold: fine.filter(held).length / Math.max(1, fine.length) };
  };
  let hold = highest / 100;
  for (let i = lowest; i <= highest; i++) { if (at(fitRows, i / 100).falseHold <= maxFalseHold) { hold = i / 100; break; } }
  const fineP = fitRows.filter((r) => r.label === "fine").map((r) => r.verdict.pReview).sort((a, b) => a - b);
  const warn = Math.round((fineP[Math.floor(fineP.length * 0.75)] ?? 0.5) * 100) / 100;
  const test = at(testRows, hold), fitted = at(fitRows, hold);
  const warnRate = testRows.filter((r) => r.label === "fine" && r.verdict.pReview >= warn && r.verdict.pReview < hold).length / Math.max(1, testRows.filter((r) => r.label === "fine").length);
  return { hold, warn, fit: { n: fitRows.length, ...fitted }, test: { n: testRows.length, ...test, warnRate } };
}

/**
 * Two judges on the same cases: `a` is the first judge with the actions it took in its own replay, `b` is a
 * second judge whose hold line is fitted here on one half of the cases (by the same hash split as `fit`).
 * Everything is reported on the other half: each alone, a hold by either, and the cases they disagree on.
 */
export function together(a: any[], b: any[], maxFalseHold = 0.02) {
  const f = fit(b, maxFalseHold, 5, 99);
  const pb = new Map(b.filter((r) => !r.error).map((r) => [String(r.id), r.verdict.pReview as number]));
  const rows = a.filter((r) => !r.error && pb.has(String(r.id)) && Number(BigInt(Bun.hash(String(r.id))) % 2n) === 1)
    .map((r) => ({ id: r.id as string, label: r.label as string, kind: r.kind as string, a: r.action === "hold", b: pb.get(String(r.id))! >= f.hold, pa: r.verdict.pReview as number, pb: pb.get(String(r.id))! }));
  const review = rows.filter((r) => r.label === "review"), fine = rows.filter((r) => r.label === "fine");
  const rate = (held: (r: typeof rows[0]) => boolean) => ({ recall: review.filter(held).length / Math.max(1, review.length), falseHold: fine.filter(held).length / Math.max(1, fine.length) });
  return {
    holdB: f.hold, n: rows.length, review: review.length, fine: fine.length,
    first: rate((r) => r.a), second: rate((r) => r.b), either: rate((r) => r.a || r.b), bothAgree: rate((r) => r.a && r.b),
    onlySecond: rows.filter((r) => r.b && !r.a), onlyFirst: rows.filter((r) => r.a && !r.b),
  };
}
