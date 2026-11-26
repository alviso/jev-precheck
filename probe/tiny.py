"""
A small transformer written out by hand and trained from nothing, as the judge.

    .venv/bin/python probe/tiny.py --train data/prompts-property.jsonl --test data/prompts-erp.jsonl

Stages 1 to 3 used a model that had read a large part of the internet before it saw a single tool call. This
one has read nothing. It starts from random numbers and sees only the training cases, so whatever it scores
on the other domain is what the cases alone can teach.

What goes in: the state of a call (the same JSON the other judges get, without the question, which is the
same for every case) as raw bytes. No tokenizer: a token is one byte, 0 to 255, plus four signs of our own:
START, ASK, YES, NO. The model reads START, the bytes, then ASK, and at ASK it has to put its weight on YES
(a person should review) or NO. p(review) = p(YES) / (p(YES) + p(NO)), the same reading as in every stage.

The model, top to bottom:

    embedding    a row of `width` numbers per token, plus a row per position (the model has no other way to
                 know that byte 40 comes before byte 41)
    blocks       each block lets every position look back at earlier positions (attention), then works on
                 what it gathered (a two-layer network), adding both results onto what was there
    unembedding  the last row of numbers at ASK, turned into one score per token

With --lm > 0 the model is also asked to predict every next byte of the state, not only the answer. That is
the task large models are pretrained on, at the scale of 1 MB of text instead of the internet.
"""
import argparse, json, math, re, time
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from sklearn.metrics import roc_auc_score

ap = argparse.ArgumentParser()
ap.add_argument("--train", required=True)
ap.add_argument("--test", required=True)
ap.add_argument("--kinds", type=int, default=54, help="how many kinds to train on")
ap.add_argument("--width", type=int, default=128)
ap.add_argument("--layers", type=int, default=4)
ap.add_argument("--heads", type=int, default=4)
ap.add_argument("--steps", type=int, default=2000, help="optimizer steps; a step is one batch")
ap.add_argument("--batch", type=int, default=16)
ap.add_argument("--lr", type=float, default=5e-4)
ap.add_argument("--dropout", type=float, default=0.1)
ap.add_argument("--part", default="state", choices=["state", "derived"], help="the whole state, or only the statements code computed")
ap.add_argument("--lm", type=float, default=0.0, help="weight of the next-byte loss; 0 trains on the answer only")
ap.add_argument("--every", type=int, default=250, help="score the unseen kinds and the other domain every this many steps")
ap.add_argument("--seed", type=int, default=0, help="starting values and the order of the cases")
ap.add_argument("--split-seed", type=int, default=0, help="which kinds are trained on; the same split as probe/train.py")
ap.add_argument("--tag", default="", help="suffix for the output files")
ap.add_argument("--hold", type=float, default=0.7)
ap.add_argument("--warn", type=float, default=0.38)
a = ap.parse_args()

START, ASK, YES, NO, VOCAB = 256, 257, 258, 259, 260
device = "mps" if torch.backends.mps.is_available() else "cpu"
torch.manual_seed(a.seed); rng = np.random.default_rng(a.seed); split_rng = np.random.default_rng(a.split_seed)


def tokens(row):
    """START, the state (or only its derived statements) as compact JSON in bytes, ASK."""
    text = row["needsHuman"]
    state = json.loads(text[text.index("STATE\n") + 6 : text.index("\n\nQUESTION")])
    return [START, *json.dumps(state["derived"] if a.part == "derived" else state, separators=(",", ":")).encode(), ASK]


load = lambda p: [dict(json.loads(l)) for l in open(p)]
train_rows, test_rows = load(a.train), load(a.test)
for r in train_rows + test_rows: r["tokens"] = tokens(r)
longest = max(len(r["tokens"]) for r in train_rows + test_rows)


class Attention(nn.Module):
    """Every position asks a question (query), every earlier position offers a label (key) and a content (value).
    The better a query fits a key, the more of that position's value flows to the asker. Several heads do this
    side by side, each with its own questions."""
    def __init__(self, width, heads):
        super().__init__()
        self.heads = heads
        self.qkv = nn.Linear(width, 3 * width, bias=False)
        self.out = nn.Linear(width, width)

    def forward(self, x, keep=None):
        B, T, W = x.shape
        q, k, v = self.qkv(x).view(B, T, 3, self.heads, W // self.heads).permute(2, 0, 3, 1, 4)  # each [B, heads, T, W / heads]
        fit = q @ k.transpose(-1, -2) / math.sqrt(W // self.heads)                               # [B, heads, T, T]
        later = torch.triu(torch.ones(T, T, dtype=torch.bool, device=x.device), 1)
        share = torch.softmax(fit.masked_fill(later, float("-inf")), dim=-1)                      # no looking ahead; each row sums to 1
        if keep is not None: keep.append(share.detach())
        return self.out((share @ v).transpose(1, 2).reshape(B, T, W))


class Block(nn.Module):
    def __init__(self, width, heads, dropout):
        super().__init__()
        self.norm1, self.norm2 = nn.LayerNorm(width), nn.LayerNorm(width)
        self.attend = Attention(width, heads)
        self.think = nn.Sequential(nn.Linear(width, 4 * width), nn.GELU(), nn.Linear(4 * width, width))
        self.drop = nn.Dropout(dropout)

    def forward(self, x, keep=None):
        x = x + self.drop(self.attend(self.norm1(x), keep))  # gather from earlier positions
        return x + self.drop(self.think(self.norm2(x)))      # work on it, position by position


class Tiny(nn.Module):
    def __init__(self, width, layers, heads, dropout, longest):
        super().__init__()
        self.token, self.position = nn.Embedding(VOCAB, width), nn.Embedding(longest, width)
        self.blocks = nn.ModuleList(Block(width, heads, dropout) for _ in range(layers))
        self.norm, self.drop = nn.LayerNorm(width), nn.Dropout(dropout)
        for m in self.modules():
            if isinstance(m, (nn.Linear, nn.Embedding)): nn.init.normal_(m.weight, std=0.02)
            if isinstance(m, nn.Linear) and m.bias is not None: nn.init.zeros_(m.bias)

    def forward(self, ids, keep=None):
        x = self.drop(self.token(ids) + self.position(torch.arange(ids.shape[1], device=ids.device)))
        for block in self.blocks: x = block(x, keep)
        return self.norm(x) @ self.token.weight.T  # the embedding table read backwards: one score per token


def batch_of(rows):
    """Cases padded to one length on the right. Nothing looks ahead, so the padding is never seen by a real position."""
    T = max(len(r["tokens"]) for r in rows)
    ids = torch.tensor([r["tokens"] + [START] * (T - len(r["tokens"])) for r in rows], device=device)
    last = torch.tensor([len(r["tokens"]) - 1 for r in rows], device=device)
    return ids, last


@torch.no_grad()
def p_review(model, rows):
    model.eval(); out = []
    order = np.argsort([len(r["tokens"]) for r in rows])
    for i in range(0, len(rows), 32):
        idx = order[i : i + 32]; ids, last = batch_of([rows[j] for j in idx])
        probs = torch.softmax(model(ids)[torch.arange(len(idx)), last], dim=-1)
        out += list(zip(idx, (probs[:, YES] / (probs[:, YES] + probs[:, NO]).clamp_min(1e-9)).tolist()))
    model.train()
    return np.array([p for _, p in sorted(out)])


def stats(rows, p, thr):
    y = np.array([r["label"] == "review" for r in rows])
    return dict(auc=float(roc_auc_score(y, p)), recall=float((p[y] >= thr).mean()), false_hold=float((p[~y] >= thr).mean()), brier=float(((p - y) ** 2).mean()))


# The same kind split as probe/train.py: four routine and four wrong kinds are never trained on.
kinds = lambda label: list(split_rng.permutation(sorted({r["kind"] for r in train_rows if r["label"] == label})))
fine_kinds, review_kinds = kinds("fine"), kinds("review")
val_kinds = set(fine_kinds[-4:] + review_kinds[-4:])
chosen = set(fine_kinds[:-4][: a.kinds // 2] + review_kinds[:-4][: a.kinds - a.kinds // 2])
val_rows = [r for r in train_rows if r["kind"] in val_kinds][:128]  # the first sixteen rounds, the same cases as in stage 3
rows = [r for r in train_rows if r["kind"] in chosen]

model = Tiny(a.width, a.layers, a.heads, a.dropout, longest).to(device)
count = sum(p.numel() for p in model.parameters())
print(f"tiny transformer on {device}: {count:,} numbers, width {a.width}, {a.layers} blocks, {a.heads} heads, up to {longest} tokens; {len(rows)} cases of {len(chosen)} kinds, {a.steps} steps of {a.batch} = {a.steps * a.batch / len(rows):.1f} passes; next-byte weight {a.lm}", flush=True)
decay = [p for n, p in model.named_parameters() if p.dim() >= 2]; rest = [p for n, p in model.named_parameters() if p.dim() < 2]
opt = torch.optim.AdamW([dict(params=decay, weight_decay=0.01), dict(params=rest, weight_decay=0.0)], lr=a.lr)
answer = {"review": YES, "fine": NO}
curve, t0, running, order, at = [], time.time(), [], [], 0
model.train()
for step in range(1, a.steps + 1):
    if at + a.batch > len(order): order, at = rng.permutation(len(rows)), 0
    picked = [rows[j] for j in order[at : at + a.batch]]; at += a.batch
    ids, last = batch_of(picked)
    scores = model(ids)
    loss_answer = F.cross_entropy(scores[torch.arange(len(picked)), last], torch.tensor([answer[r["label"]] for r in picked], device=device))
    loss = loss_answer
    if a.lm:  # every position predicts the token after it; padding does not count
        nxt = ids[:, 1:].clone(); nxt[torch.arange(ids.shape[1] - 1, device=device)[None] >= last[:, None]] = -100
        loss_bytes = F.cross_entropy(scores[:, :-1].reshape(-1, VOCAB), nxt.reshape(-1), ignore_index=-100)
        loss = loss + a.lm * loss_bytes
    warm = min(1.0, step / 100); fade = 0.5 * (1 + math.cos(math.pi * step / a.steps))  # ramp up, then ease down to zero
    for g in opt.param_groups: g["lr"] = a.lr * warm * fade
    opt.zero_grad(); loss.backward(); nn.utils.clip_grad_norm_(model.parameters(), 1.0); opt.step()
    running.append((loss_answer.item(), loss_bytes.item() if a.lm else 0.0))
    if step % 50 == 0 and device == "mps": torch.mps.empty_cache()
    if step % a.every == 0 or step == a.steps:
        v, t = stats(val_rows, p_review(model, val_rows), a.hold), stats(test_rows, p_review(model, test_rows), a.hold)
        la, lb = np.mean(running[-a.every:], axis=0)
        curve.append(dict(step=step, loss_answer=float(la), loss_bytes=float(lb), val_auc=v["auc"], test_auc=t["auc"]))
        print(f"  step {step:>5} answer loss {la:.3f}{f' bytes {lb:.3f}' if a.lm else ''}  unseen kinds auc {v['auc']:.3f}  other domain auc {t['auc']:.3f}  {time.time() - t0:.0f}s{f' gpu {torch.mps.driver_allocated_memory() / 2**30:.1f} GB' if device == 'mps' else ''}", flush=True)

p_train, p_val, p_test = p_review(model, rows[:864]), p_review(model, val_rows), p_review(model, test_rows)
tr, v, t = stats(rows[:864], p_train, a.hold), stats(val_rows, p_val, a.hold), stats(test_rows, p_test, a.hold)
print(f"trained cases: auc {tr['auc']:.3f} recall {tr['recall'] * 100:.1f}% false holds {tr['false_hold'] * 100:.1f}%")
print(f"unseen kinds, same domain: auc {v['auc']:.3f} recall {v['recall'] * 100:.1f}% false holds {v['false_hold'] * 100:.1f}%")
print(f"other domain: auc {t['auc']:.3f} recall {t['recall'] * 100:.1f}% false holds {t['false_hold'] * 100:.1f}% brier {t['brier']:.3f} at {a.hold}", flush=True)

name = f"tiny-w{a.width}-l{a.layers}" + (f"-{a.tag}" if a.tag else "")
with open(f"data/replay-erp-{name}.jsonl", "w") as out:  # replay format, for `precheck score`
    for r, p in zip(test_rows, p_test):
        action = "hold" if p >= a.hold else "warn" if p >= a.warn else "flow"
        out.write(json.dumps(dict(id=r["id"], label=r["label"], kind=r["kind"], action=action, hit=(action == "hold") == (r["label"] == "review"),
                                  verdict=dict(pReview=float(p), issue="other", pSelfAdvocating=0, latencyMs=0, inputTokens=len(r["tokens"]), judge=name))) + "\n")
torch.save(dict(args=vars(a), longest=longest, state=model.state_dict()), f"data/{name}.pt")
json.dump(dict(args=vars(a), numbers=count, cases=len(rows), validation_kinds=sorted(val_kinds), train=tr, val=v, test=t, curve=curve, seconds=round(time.time() - t0)), open(f"data/{name}.json", "w"), indent=1)
