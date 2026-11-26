"""
One forward pass per case through a Hugging Face model, keeping two things from the last prompt position:
the hidden state after every layer (what a probe reads) and the next-token distribution (what the model says).

    .venv/bin/python probe/extract.py data/prompts-erp.jsonl --model Qwen/Qwen3-1.7B

The last prompt position is the one whose output is the answer token, so every layer's vector there is the
model's running summary of the whole case, state and question included.
"""
import argparse, json, re, time
import numpy as np
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

ap = argparse.ArgumentParser()
ap.add_argument("prompts")
ap.add_argument("--model", default="Qwen/Qwen3-1.7B")
ap.add_argument("--question", default="needsHuman")
ap.add_argument("--limit", type=int)
ap.add_argument("--out")
a = ap.parse_args()

rows = [json.loads(l) for l in open(a.prompts)][: a.limit]
device = "mps" if torch.backends.mps.is_available() else "cpu"
tok = AutoTokenizer.from_pretrained(a.model)
model = AutoModelForCausalLM.from_pretrained(a.model, dtype=torch.float16 if device == "mps" else torch.float32).to(device).eval()

# Spellings of one answer are separate tokens ("yes", " yes", "Yes"). With the weights in hand the whole
# vocabulary is visible, not a top 20, so the yes and no mass is exact.
vocab = [tok.decode([i]).strip().lower() for i in range(len(tok))]
yes_ids = torch.tensor([i for i, w in enumerate(vocab) if w == "yes"], device=device)
no_ids = torch.tensor([i for i, w in enumerate(vocab) if w == "no"], device=device)

def render(row):
    messages = [{"role": "system", "content": row["system"]}, {"role": "user", "content": row[a.question]}]
    # enable_thinking=False makes Qwen's template end with an empty think block, so the next token is the answer.
    return tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, enable_thinking=False)

H, p_yes, p_no, top, n_tokens = [], [], [], [], []
t0 = time.time()
with torch.no_grad():
    for k, row in enumerate(rows):
        ids = tok(render(row), return_tensors="pt", add_special_tokens=False).to(device)
        out = model(**ids, output_hidden_states=True)
        # hidden_states: the embedding output, then the residual stream after each layer; each is [1, tokens, width].
        H.append(torch.stack([h[0, -1] for h in out.hidden_states]).float().cpu().numpy().astype(np.float16))
        probs = torch.softmax(out.logits[0, -1].float(), dim=-1)
        p_yes.append(probs[yes_ids].sum().item()); p_no.append(probs[no_ids].sum().item())
        top.append(tok.decode([int(probs.argmax())])); n_tokens.append(ids["input_ids"].shape[1])
        if (k + 1) % 50 == 0: print(f"{k + 1}/{len(rows)} {time.time() - t0:.0f}s", flush=True)

H = np.stack(H)  # [cases, layers + 1, width]
slug = re.sub(r"[^a-z0-9.]+", "-", a.model.split("/")[-1].lower())
out = a.out or f"data/hidden-{slug}-{a.question}.npz"
np.savez_compressed(out, H=H, p_yes=np.array(p_yes), p_no=np.array(p_no), tokens=np.array(n_tokens),
                    id=np.array([r["id"] for r in rows]), label=np.array([r["label"] for r in rows]), kind=np.array([r["kind"] for r in rows]),
                    top=np.array(top), model=a.model, question=a.question, seconds=time.time() - t0)
mass = np.array(p_yes) + np.array(p_no)
print(f"{len(rows)} cases, hidden states {H.shape} in {out}, {time.time() - t0:.0f}s")
print(f"rendered prompt ends with: {render(rows[0])[-60:]!r}")
print(f"yes+no mass: min {mass.min():.3f} median {np.median(mass):.3f}; first tokens seen: {sorted(set(top))}")
