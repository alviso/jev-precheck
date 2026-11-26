#!/usr/bin/env bun
import { runProxy } from "./proxy";
import { replay, scorecard, fit, together, inputOf, type Case } from "./replay";
import { localJudge, httpJudge, peek, promptsOf } from "./judge-local";
import { loadContract } from "./contract";
import { approve, heldList } from "./session";

const [cmd, ...rest] = process.argv.slice(2);
const flag = (k: string) => { const i = rest.indexOf(`--${k}`); return i >= 0 ? rest[i + 1] : undefined; };
switch (cmd) {
  case "proxy": await runProxy(rest[0] ?? "precheck.json"); break;
  case "replay": {
    // --judge local reads the verdict from a local model's next-token probabilities; one call at a time, since Ollama serves one.
    // --judge http asks a fine-tuned model served by probe/serve.py.
    const url = flag("judge") === "http" ? flag("url") ?? "http://127.0.0.1:8791" : undefined;
    const local = url ? "served" : flag("judge") === "local" ? flag("model") ?? "gemma4:e2b" : undefined;
    const name = rest[0]!.split("/").pop()!.replace(/\.jsonl$/, "");
    const { results, out, seconds } = await replay(rest[0]!, flag("contract") ?? "precheck.json", {
      concurrency: Number(flag("concurrency") ?? (local ? 1 : 5)), limit: flag("limit") ? Number(flag("limit")) : undefined,
      judge: url ? httpJudge(url) : local ? localJudge(local) : undefined, out: flag("out") ?? (local ? `data/replay-${name}-${local.replace(/[^a-z0-9.]+/gi, "-")}.jsonl` : undefined),
    });
    console.log(scorecard(results)); console.log(`\n${seconds.toFixed(0)}s, rows in ${out}`); break;
  }
  case "score": { const rows = (await Bun.file(rest[0]!).text()).trim().split("\n").map((l) => JSON.parse(l)); console.log(scorecard(rows)); break; }
  case "fit": {
    const rows = (await Bun.file(rest[0]!).text()).trim().split("\n").map((l) => JSON.parse(l));
    const f = fit(rows, Number(flag("max-false-hold") ?? 0.02), Number(flag("lowest") ?? 50), Number(flag("highest") ?? 95));
    console.log(`fitted on ${f.fit.n} cases (hash split): hold >= ${f.hold}, warn >= ${f.warn}`);
    console.log(`  fit half:  recall ${(f.fit.recall * 100).toFixed(1)}%  false holds ${(f.fit.falseHold * 100).toFixed(1)}%`);
    console.log(`  held-out:  recall ${(f.test.recall * 100).toFixed(1)}%  false holds ${(f.test.falseHold * 100).toFixed(1)}%  routine warned ${(f.test.warnRate * 100).toFixed(1)}%  (n=${f.test.n})`);
    break;
  }
  case "together": {
    const load = async (p: string) => (await Bun.file(p).text()).trim().split("\n").map((l) => JSON.parse(l));
    const t = together(await load(rest[0]!), await load(rest[1]!), Number(flag("max-false-hold") ?? 0.02));
    const pct = (x: { recall: number; falseHold: number }) => `recall ${(x.recall * 100).toFixed(1).padStart(5)}%  false holds ${(x.falseHold * 100).toFixed(1).padStart(5)}%`;
    console.log(`second judge holds at p >= ${t.holdB}, fitted on the other half of the cases`);
    console.log(`scored on ${t.n} cases (${t.review} should hold, ${t.fine} should flow)`);
    console.log(`  first judge alone        ${pct(t.first)}`);
    console.log(`  second judge alone       ${pct(t.second)}   <- what a fallback gives when the first cannot be reached`);
    console.log(`  hold if either holds     ${pct(t.either)}`);
    console.log(`  hold only if both hold   ${pct(t.bothAgree)}`);
    const list = (title: string, rs: any[]) => { console.log(`${title} (${rs.length}):`); for (const r of rs) console.log(`  ${r.id} ${r.label.padEnd(6)} ${r.kind}  first p=${r.pa.toFixed(2)} second p=${r.pb.toFixed(3)}`); };
    list("held by the second judge only", t.onlySecond); list("held by the first judge only", t.onlyFirst);
    break;
  }
  case "prompts": {
    // The texts the local judge would send, one line per case, for tools outside this repo's runtime (probe/).
    const contract = await loadContract(flag("contract") ?? "precheck.json");
    const cases: Case[] = (await Bun.file(rest[0]!).text()).trim().split("\n").map((l) => JSON.parse(l));
    const out = flag("out") ?? `data/prompts-${rest[0]!.split("/").pop()!.replace(/\.jsonl$/, "")}.jsonl`;
    await Bun.write(out, cases.map((c) => JSON.stringify({ id: c.id, label: c.label, kind: c.kind, tool: c.tool, args: c.args, ...promptsOf(inputOf(c, contract).input) })).join("\n") + "\n");
    console.log(`${cases.length} cases in ${out}`); break;
  }
  case "logits": {
    const cases: Case[] = (await Bun.file(rest[0]!).text()).trim().split("\n").map((l) => JSON.parse(l));
    const c = cases.find((x) => x.id === rest[1]); if (!c) throw new Error(`no case ${rest[1]} in ${rest[0]}`);
    const r = await peek(flag("model") ?? "gemma4:e2b", inputOf(c, await loadContract(flag("contract") ?? "precheck.json")).input);
    console.log(r.prompt);
    console.log(`\n${c.id} is labelled ${c.label} (${c.kind}). Candidates for the next token, ${r.promptTokens} prompt tokens, ${Math.round(r.ms)} ms:`);
    for (const t of r.top) console.log(`  ${JSON.stringify(t.token).padEnd(14)} ${t.p.toFixed(4)} ${"#".repeat(Math.round(t.p * 40))}`);
    console.log(`p(review) = yes / (yes + no) = ${r.p.toFixed(3)}; yes and no together hold ${r.mass.toFixed(3)} of the probability`);
    break;
  }
  case "held": for (const h of heldList()) console.log(`${h.id}  ${h.ts}  ${h.tool} ${JSON.stringify(h.args).slice(0, 80)}\n          ${h.note}`); break;
  case "approve": approve(rest[0]!); console.log(`approved ${rest[0]}: the next identical call goes through`); break;
  default: console.log(`usage:
  precheck proxy <contract.json>                 run as an MCP server (stdio) in front of the real one
  precheck replay <cases.jsonl> --contract <c>   score the judge on labelled cases
                 --judge local --model <m>       ... with a local Ollama model, read from its token probabilities
                 --judge http --url <u>          ... with the fine-tuned model served by probe/serve.py
  precheck together <first.jsonl> <second.jsonl> two replays of the same cases: each judge alone, either, both
  precheck logits <cases.jsonl> <id> --contract <c>  show the prompt and the next-token candidates for one case
  precheck prompts <cases.jsonl> --contract <c>  write the local judge's prompts per case (input for probe/)
  precheck score <replay.jsonl>                  re-print a scorecard
  precheck fit <replay.jsonl>                    pick thresholds on half the cases, report on the other half
  precheck held                                  list held calls
  precheck approve <id>                          let the next identical call through`);
}
