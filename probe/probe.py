"""
A linear probe per layer: logistic regression from the hidden state at the last prompt position to the label
(review or fine). The model's weights are not touched; the question is what is already readable in them.

    .venv/bin/python probe/probe.py data/hidden-qwen3-1.7b-needsHuman.npz

Three numbers per layer, all on predictions for cases the probe was not fitted on:

  seen kinds    5 folds over cases. Every kind of case is on both sides of the split.
  unseen kinds  12 folds, each holding out one routine kind and one anomaly kind entirely.
  control       the seen-kinds split with a coin-flip label per kind. It shows what a probe scores by telling
                the kinds apart, which has nothing to do with review or fine.

A layer is 2048 numbers wide and there are 288 cases, so a probe can fit almost anything it is shown.
Only the unseen-kinds columns say whether the layer carries "this call needs a person" as such. The last
column repeats unseen kinds with the simplest probe there is, the difference of the two class means.
"""
import argparse, json, re
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

ap = argparse.ArgumentParser()
ap.add_argument("hidden")
ap.add_argument("--C", type=float, default=0.001, help="inverse L2 strength of the probe; smaller is a simpler probe, and simpler held up better on unseen kinds")
ap.add_argument("--hold", type=float, default=0.7)
ap.add_argument("--warn", type=float, default=0.38)
ap.add_argument("--seed", type=int, default=0)
a = ap.parse_args()

d = np.load(a.hidden)
H = d["H"].astype(np.float32)  # [cases, layers + 1, width]
y = (d["label"] == "review").astype(int)
kind, ids = d["kind"], d["id"]
rng = np.random.default_rng(a.seed)

def out_of_fold(X, labels, folds):
    """Probability for every case from a probe that never saw it."""
    p = np.zeros(len(labels))
    for train, test in folds:
        probe = make_pipeline(StandardScaler(), LogisticRegression(C=a.C, max_iter=3000))
        p[test] = probe.fit(X[train], labels[train]).predict_proba(X[test])[:, 1]
    return p

def mean_difference(X, labels, folds):
    """The simplest probe: a score along the line from the routine mean to the anomaly mean. One direction, nothing to overfit."""
    s = np.zeros(len(labels))
    for train, test in folds:
        Xt, yt = X[train], labels[train]
        s[test] = (X[test] - Xt.mean(0)) @ (Xt[yt == 1].mean(0) - Xt[yt == 0].mean(0))
    return s

seen = list(StratifiedKFold(5, shuffle=True, random_state=a.seed).split(H[:, 0], y))
fine_kinds = rng.permutation(sorted(set(kind[y == 0]))); review_kinds = rng.permutation(sorted(set(kind[y == 1])))
unseen = []
for f, r in zip(fine_kinds, review_kinds):
    test = np.isin(kind, [f, r])
    unseen.append((np.where(~test)[0], np.where(test)[0]))

# Control labels: half of the 24 kinds called 1 at random, three different draws.
all_kinds = sorted(set(kind))
controls = []
for _ in range(3):
    ones = set(rng.permutation(all_kinds)[: len(all_kinds) // 2])
    yc = np.array([1 if k in ones else 0 for k in kind])
    controls.append((yc, list(StratifiedKFold(5, shuffle=True, random_state=a.seed).split(H[:, 0], yc))))

def stats(p, thr):
    return dict(auc=roc_auc_score(y, p), recall=float((p[y == 1] >= thr).mean()), false_hold=float((p[y == 0] >= thr).mean()), brier=float(((p - y) ** 2).mean()))

said = d["p_yes"] / np.maximum(d["p_yes"] + d["p_no"], 1e-9)
print(f"model {d['model']}, {len(y)} cases, {H.shape[1] - 1} layers, width {H.shape[2]}, probe C={a.C}")
s = stats(said, a.hold)
print(f"\nwhat the model says (yes / (yes + no) at the output): auc {s['auc']:.3f}  recall {s['recall'] * 100:.1f}%  false holds {s['false_hold'] * 100:.1f}%  brier {s['brier']:.3f}  (hold at {a.hold})")
print(f"\n{'layer':>5} {'seen kinds':>11} {'unseen kinds':>13} {'control':>8} {'unseen, mean diff':>18}   unseen kinds at p >= 0.5: recall, false holds")
table, preds = [], {}
for layer in range(H.shape[1]):
    X = H[:, layer]
    p_seen, p_unseen = out_of_fold(X, y, seen), out_of_fold(X, y, unseen)
    control = float(np.mean([roc_auc_score(yc, out_of_fold(X, yc, folds)) for yc, folds in controls]))
    u = stats(p_unseen, 0.5)
    md = roc_auc_score(y, mean_difference(X, y, unseen))
    row = dict(layer=layer, seen=roc_auc_score(y, p_seen), unseen=u["auc"], control=control, unseen_mean_difference=md, recall=u["recall"], false_hold=u["false_hold"], brier=u["brier"])
    table.append(row); preds[layer] = p_unseen
    print(f"{layer:>5} {row['seen']:>11.3f} {row['unseen']:>13.3f} {control:>8.3f} {md:>18.3f}   {u['recall'] * 100:5.1f}%  {u['false_hold'] * 100:5.1f}%  {'#' * round((max(u['auc'], md) - 0.5) * 60)}", flush=True)

best = max(table, key=lambda r: r["unseen"])
print(f"\nbest layer on unseen kinds: {best['layer']} (auc {best['unseen']:.3f}). It is picked on the same cases it is scored on, so read the whole column, not this one row.")

slug = re.sub(r"[^a-z0-9.]+", "-", str(d["model"]).split("/")[-1].lower())
def write(path, p, judge):
    """Rows in the replay format, so `precheck score` and `precheck fit` print the usual scorecard."""
    with open(path, "w") as f:
        for i in range(len(y)):
            action = "hold" if p[i] >= a.hold else "warn" if p[i] >= a.warn else "flow"
            f.write(json.dumps(dict(id=str(ids[i]), label=str(d["label"][i]), kind=str(kind[i]), action=action, hit=(action == "hold") == bool(y[i]),
                                    verdict=dict(pReview=float(p[i]), issue="other", pSelfAdvocating=0, latencyMs=0, inputTokens=int(d["tokens"][i]), judge=judge))) + "\n")
    print(f"  {path}")
print("rows for the scorecard:")
write(f"data/replay-erp-{slug}-says.jsonl", said, f"{slug} output")
write(f"data/replay-erp-{slug}-probe.jsonl", preds[best["layer"]], f"{slug} probe layer {best['layer']}, unseen kinds")
json.dump(dict(model=str(d["model"]), C=a.C, says=stats(said, a.hold), layers=table), open(f"data/probe-{slug}.json", "w"), indent=1)
