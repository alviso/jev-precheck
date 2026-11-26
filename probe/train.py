"""
Fine-tune the judge with LoRA written out by hand, on one domain, and score it on another.

    .venv/bin/python probe/train.py --train data/prompts-property.jsonl --test data/prompts-erp.jsonl --kinds 0 12 54

LoRA in one paragraph: every weight matrix W of the model stays frozen. Next to chosen ones (here the query
and value projections of every attention layer) sits a pair of small matrices, A (r x in) and B (out x r),
and the layer computes W x + (alpha / r) * B A x. Only A and B are trained. B starts at zero, so before the
first step the model is exactly the untrained one. With r = 8 that is about 1.6 million trained numbers
against 1.7 billion frozen ones.

The loss is the same thing stage 1 reads: at the last prompt position, cross-entropy between the next-token
distribution and the token "yes" (label review) or "no" (label fine).

Kinds, not cases, are the unit. `--kinds N` trains on N kinds of case (half routine, half wrong, nested so a
larger run contains the smaller one); eight more kinds are never trained on and serve to pick the hold
threshold; the test file is a different domain with different tools.
"""
import argparse, json, math, re, time
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from sklearn.metrics import roc_auc_score
from transformers import AutoModelForCausalLM, AutoTokenizer

ap = argparse.ArgumentParser()
ap.add_argument("--train", required=True)
ap.add_argument("--test", required=True)
ap.add_argument("--model", default="Qwen/Qwen3-1.7B")
ap.add_argument("--kinds", type=int, nargs="+", default=[0, 12, 54], help="how many kinds to train on, one run each; 0 is the untrained model")
ap.add_argument("--rank", type=int, default=8)
ap.add_argument("--alpha", type=float, default=16)
ap.add_argument("--lr", type=float, default=2e-4)
ap.add_argument("--epochs", type=int, default=2)
ap.add_argument("--min-passes", type=int, default=576, help="small runs repeat their cases until they have made this many training passes, so runs differ in kinds, not in steps")
ap.add_argument("--accumulate", type=int, default=8, help="cases per optimizer step")
ap.add_argument("--limit", type=int, help="cap on training cases per run, for a smoke test")
ap.add_argument("--eval-limit", type=int, help="cap on validation and test cases, for a smoke test")
ap.add_argument("--dtype", default="bfloat16", help="number format of the frozen weights")
ap.add_argument("--seed", type=int, default=0, help="starting values of the adapters and the order of the cases")
ap.add_argument("--split-seed", type=int, default=0, help="which kinds are trained on and which eight are validation; kept apart from --seed so that runs with different seeds train on the same cases")
ap.add_argument("--tag", default="", help="suffix for the output files, so a second seed does not overwrite the first")
ap.add_argument("--hold", type=float, default=0.7)
ap.add_argument("--warn", type=float, default=0.38)
a = ap.parse_args()

load = lambda p: [json.loads(l) for l in open(p)]
train_rows, test_rows = load(a.train), load(a.test)
device = "mps" if torch.backends.mps.is_available() else "cpu"
torch.manual_seed(a.seed); rng = np.random.default_rng(a.seed); split_rng = np.random.default_rng(a.split_seed)
tok = AutoTokenizer.from_pretrained(a.model)
# The frozen weights sit in bfloat16: half the memory of float32 and about twice the speed on this Mac, with the
# same range of magnitudes, so small gradients survive the trip back through 28 layers (float16 would round
# them to zero). It keeps only about three significant digits, which is why the adapters stay in float32.
model = AutoModelForCausalLM.from_pretrained(a.model, dtype=getattr(torch, a.dtype)).to(device).eval()
for p in model.parameters(): p.requires_grad_(False)


class LoRALinear(nn.Module):
    """A frozen linear layer plus a trainable low-rank update: W x + (alpha / r) * B A x."""
    def __init__(self, base: nn.Linear, r: int, alpha: float):
        super().__init__()
        self.base, self.scale = base, alpha / r
        self.A = nn.Parameter(torch.empty(r, base.in_features, device=base.weight.device))
        self.B = nn.Parameter(torch.zeros(base.out_features, r, device=base.weight.device))
        self.reset()

    def reset(self):
        nn.init.normal_(self.A, std=1 / math.sqrt(self.A.shape[1]))  # A random, B zero: the product starts at zero
        nn.init.zeros_(self.B)

    def forward(self, x):
        return self.base(x) + ((x.float() @ self.A.T @ self.B.T) * self.scale).to(x.dtype)


adapters = []
for layer in model.model.layers:
    for name in ("q_proj", "v_proj"):
        wrapped = LoRALinear(getattr(layer.self_attn, name), a.rank, a.alpha)
        setattr(layer.self_attn, name, wrapped); adapters.append(wrapped)
trainable = [p for ad in adapters for p in (ad.A, ad.B)]
print(f"{a.model} on {device}: {sum(p.numel() for p in trainable):,} trained numbers in {len(adapters)} adapters, {sum(p.numel() for p in model.parameters()) - sum(p.numel() for p in trainable):,} frozen", flush=True)

vocab = [tok.decode([i]).strip().lower() for i in range(len(tok))]
yes_ids = torch.tensor([i for i, w in enumerate(vocab) if w == "yes"], device=device)
no_ids = torch.tensor([i for i, w in enumerate(vocab) if w == "no"], device=device)
target = {"review": tok.encode("yes", add_special_tokens=False), "fine": tok.encode("no", add_special_tokens=False)}
assert all(len(v) == 1 for v in target.values()), "yes and no must each be one token"


def last_logits(row):
    """Logits for the token after the prompt. Only the last position goes through the output head."""
    messages = [{"role": "system", "content": row["system"]}, {"role": "user", "content": row["needsHuman"]}]
    text = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, enable_thinking=False)
    ids = tok(text, return_tensors="pt", add_special_tokens=False).to(device)
    return model.lm_head(model.model(**ids).last_hidden_state[0, -1]).float()


@torch.no_grad()
def p_review(rows):
    out = []
    for row in rows:
        probs = torch.softmax(last_logits(row), dim=-1)
        y, n = probs[yes_ids].sum().item(), probs[no_ids].sum().item()
        out.append(y / max(y + n, 1e-9))
    return np.array(out)


def stats(rows, p, thr):
    y = np.array([r["label"] == "review" for r in rows])
    return dict(auc=float(roc_auc_score(y, p)), recall=float((p[y] >= thr).mean()), false_hold=float((p[~y] >= thr).mean()), brier=float(((p - y) ** 2).mean()))


def fit_threshold(rows, p, max_false_hold=0.02):
    """Lowest hold threshold with false holds at or under the cap, on cases that were not trained on."""
    y = np.array([r["label"] == "review" for r in rows])
    for thr in np.arange(0.05, 0.96, 0.01):
        if (p[~y] >= thr).mean() <= max_false_hold: return round(float(thr), 2)
    return 0.95


# Kinds are shuffled once. The last four routine and four wrong kinds are validation and never trained on.
kinds = lambda label: list(split_rng.permutation(sorted({r["kind"] for r in train_rows if r["label"] == label})))
fine_kinds, review_kinds = kinds("fine"), kinds("review")
val_kinds = set(fine_kinds[-4:] + review_kinds[-4:])
fine_kinds, review_kinds = fine_kinds[:-4], review_kinds[:-4]
val_rows = [r for r in train_rows if r["kind"] in val_kinds][: a.eval_limit]
test_rows = test_rows[: a.eval_limit]
slug = re.sub(r"[^a-z0-9.]+", "-", a.model.split("/")[-1].lower())
tag = f"-{a.tag}" if a.tag else ""
# Runs add to the same summary file, so a ladder can be trained one process per step: memory held by the
# Metal backend builds up over a long process, and a fresh one starts clean.
try: summary = [r for r in json.load(open(f"data/lora-{slug}{tag}.json"))["runs"] if r["kinds"] not in a.kinds]
except FileNotFoundError: summary = []

for k in a.kinds:
    for ad in adapters: ad.reset()
    chosen = set(fine_kinds[: k // 2] + review_kinds[: k - k // 2])
    rows = [r for r in train_rows if r["kind"] in chosen][: a.limit]
    t0 = time.time()
    if rows:
        opt = torch.optim.AdamW(trainable, lr=a.lr, weight_decay=0.0)
        epochs = max(a.epochs, math.ceil(a.min_passes / len(rows)))
        steps = epochs * math.ceil(len(rows) / a.accumulate); step = 0
        model.train()
        for epoch in range(epochs):
            order = rng.permutation(len(rows)); running = []
            for i, j in enumerate(order):
                row = rows[j]
                loss = F.cross_entropy(last_logits(row)[None], torch.tensor(target[row["label"]], device=device))
                (loss / a.accumulate).backward(); running.append(loss.item())
                if (i + 1) % a.accumulate == 0 or i + 1 == len(order):
                    for g in opt.param_groups: g["lr"] = a.lr * (1 - step / steps)  # linear decay to zero
                    opt.step(); opt.zero_grad(); step += 1
                    # Prompts differ in length, so the Metal backend keeps a cached buffer for every size it has
                    # seen and its footprint creeps up. Handing the cache back each step keeps it flat.
                    if device == "mps": torch.mps.empty_cache()
                if (i + 1) % 96 == 0 or i + 1 == len(order):
                    print(f"  kinds {k} epoch {epoch + 1}/{epochs} case {i + 1}/{len(order)} loss {np.mean(running[-96:]):.3f} {time.time() - t0:.0f}s{f' gpu {torch.mps.driver_allocated_memory() / 2**30:.1f} GB' if device == 'mps' else ''}", flush=True)
            if device == "mps": torch.mps.empty_cache()
        model.eval()
    train_seconds = time.time() - t0
    p_val, p_test = p_review(val_rows), p_review(test_rows)
    thr = fit_threshold(val_rows, p_val)
    row = dict(kinds=k, cases=len(rows), train_seconds=round(train_seconds), val=stats(val_rows, p_val, a.hold), test=stats(test_rows, p_test, a.hold), fitted_hold=thr, test_at_fitted=stats(test_rows, p_test, thr))
    summary.append(row); summary.sort(key=lambda r: r["kinds"])
    t, f = row["test"], row["test_at_fitted"]
    print(f"kinds {k:>3} ({len(rows)} cases, {train_seconds:.0f}s)  unseen kinds, same domain: auc {row['val']['auc']:.3f}   other domain: auc {t['auc']:.3f} recall {t['recall'] * 100:.1f}% false holds {t['false_hold'] * 100:.1f}% brier {t['brier']:.3f} at {a.hold}; at hold {thr} fitted on the unseen kinds: recall {f['recall'] * 100:.1f}% false holds {f['false_hold'] * 100:.1f}%", flush=True)
    with open(f"data/replay-erp-{slug}-lora-k{k}{tag}.jsonl", "w") as out:  # replay format, for `precheck score`
        for r, p in zip(test_rows, p_test):
            action = "hold" if p >= a.hold else "warn" if p >= a.warn else "flow"
            out.write(json.dumps(dict(id=r["id"], label=r["label"], kind=r["kind"], action=action, hit=(action == "hold") == (r["label"] == "review"),
                                      verdict=dict(pReview=float(p), issue="other", pSelfAdvocating=0, latencyMs=0, inputTokens=0, judge=f"{slug} lora, {k} kinds"))) + "\n")
    if rows: torch.save({f"{i}.{n}": getattr(ad, n).detach().cpu() for i, ad in enumerate(adapters) for n in ("A", "B")}, f"data/lora-{slug}-k{k}{tag}.pt")
    json.dump(dict(model=a.model, rank=a.rank, alpha=a.alpha, lr=a.lr, epochs=a.epochs, seed=a.seed, split_seed=a.split_seed, validation_kinds=sorted(val_kinds), runs=summary), open(f"data/lora-{slug}{tag}.json", "w"), indent=1)
