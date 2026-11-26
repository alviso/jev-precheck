"""
The plainest learner there is, as a floor for probe/tiny.py: count short runs of characters in the state and
fit a logistic regression on the counts. No order beyond five characters, no layers, no attention.

    .venv/bin/python probe/ngram.py --train data/prompts-property.jsonl --test data/prompts-erp.jsonl

Same input as the tiny transformer (the state as compact JSON) and the same kind split as probe/train.py.
With --part derived it sees only the statements that code computed, which is the flag rule with learned weights.
"""
import argparse, json
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import make_pipeline

ap = argparse.ArgumentParser()
ap.add_argument("--train", required=True)
ap.add_argument("--test", required=True)
ap.add_argument("--part", default="state", choices=["state", "derived"], help="the whole state, or only the statements code computed")
ap.add_argument("--hold", type=float, default=0.7)
ap.add_argument("--split-seed", type=int, default=0)
a = ap.parse_args()


def text(row):
    t = row["needsHuman"]; state = json.loads(t[t.index("STATE\n") + 6 : t.index("\n\nQUESTION")])
    return json.dumps(state["derived"] if a.part == "derived" else state, separators=(",", ":"))


load = lambda p: [json.loads(l) for l in open(p)]
train_rows, test_rows = load(a.train), load(a.test)
rng = np.random.default_rng(a.split_seed)
kinds = lambda label: list(rng.permutation(sorted({r["kind"] for r in train_rows if r["label"] == label})))
fine_kinds, review_kinds = kinds("fine"), kinds("review")
val_kinds = set(fine_kinds[-4:] + review_kinds[-4:])
val_rows = [r for r in train_rows if r["kind"] in val_kinds][:128]
rows = [r for r in train_rows if r["kind"] not in val_kinds]
y = lambda rs: np.array([r["label"] == "review" for r in rs])

for label, analyzer, span in (("runs of 1 to 5 characters", "char", (1, 5)), ("words and word pairs", "word", (1, 2))):
    model = make_pipeline(TfidfVectorizer(analyzer=analyzer, ngram_range=span, sublinear_tf=True, token_pattern=r"[A-Za-z_]+|\d+"), LogisticRegression(C=10, max_iter=5000))
    model.fit([text(r) for r in rows], y(rows))
    out = []
    for name, rs in (("trained cases", rows[:864]), ("unseen kinds, same domain", val_rows), ("other domain", test_rows)):
        p = model.predict_proba([text(r) for r in rs])[:, 1]
        out.append(f"{name}: auc {roc_auc_score(y(rs), p):.3f} recall {(p[y(rs)] >= a.hold).mean() * 100:.1f}% false holds {(p[~y(rs)] >= a.hold).mean() * 100:.1f}%")
    print(f"{a.part}, {label}, {len(rows)} cases, {len(model[0].vocabulary_):,} features\n  " + "\n  ".join(out))
