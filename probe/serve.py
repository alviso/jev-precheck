"""
Serve the fine-tuned judge on this machine, so the proxy can ask it.

    .venv/bin/python probe/serve.py --adapters data/lora-qwen3-1.7b-k54.pt

It listens on 127.0.0.1 only. One request is one forward pass:

    POST /judge  {"system": "...", "prompt": "..."}   ->  {"p": 0.93, "ms": 310, "tokens": 512, "judge": "qwen3-1.7b lora"}
    GET  /health                                      ->  {"ok": true, "judge": "..."}

The adapters stay next to the frozen weights, as in training, and are not folded into them. Folding
(W + (alpha / r) * B A) costs nothing at run time, but the frozen weights are stored in bfloat16 with about
three significant digits, and most of a small update would be rounded away.
"""
import argparse, json, re, time
from http.server import BaseHTTPRequestHandler, HTTPServer
import torch
import torch.nn as nn
from transformers import AutoModelForCausalLM, AutoTokenizer

ap = argparse.ArgumentParser()
ap.add_argument("--adapters", required=True, help="a .pt file written by probe/train.py")
ap.add_argument("--model", default="Qwen/Qwen3-1.7B")
ap.add_argument("--rank", type=int, default=8)
ap.add_argument("--alpha", type=float, default=16)
ap.add_argument("--dtype", default="bfloat16")
ap.add_argument("--port", type=int, default=8791)
a = ap.parse_args()

device = "mps" if torch.backends.mps.is_available() else "cpu"
tok = AutoTokenizer.from_pretrained(a.model)
model = AutoModelForCausalLM.from_pretrained(a.model, dtype=getattr(torch, a.dtype)).to(device).eval()
for p in model.parameters(): p.requires_grad_(False)


class LoRALinear(nn.Module):
    """The same layer as in probe/train.py: W x + (alpha / r) * B A x, with A and B read from the file."""
    def __init__(self, base, A, B, scale):
        super().__init__()
        self.base, self.scale = base, scale
        self.A, self.B = A.to(base.weight.device), B.to(base.weight.device)

    def forward(self, x):
        return self.base(x) + ((x.float() @ self.A.T @ self.B.T) * self.scale).to(x.dtype)


saved = torch.load(a.adapters, map_location="cpu")
i = 0
for layer in model.model.layers:
    for name in ("q_proj", "v_proj"):
        setattr(layer.self_attn, name, LoRALinear(getattr(layer.self_attn, name), saved[f"{i}.A"], saved[f"{i}.B"], a.alpha / a.rank)); i += 1
assert i * 2 == len(saved), "the adapter file does not fit this model"

vocab = [tok.decode([t]).strip().lower() for t in range(len(tok))]
yes_ids = torch.tensor([t for t, w in enumerate(vocab) if w == "yes"], device=device)
no_ids = torch.tensor([t for t, w in enumerate(vocab) if w == "no"], device=device)
judge = f"{re.sub(r'[^a-z0-9.]+', '-', a.model.split('/')[-1].lower())} lora"


@torch.no_grad()
def p_review(system, prompt):
    text = tok.apply_chat_template([{"role": "system", "content": system}, {"role": "user", "content": prompt}], tokenize=False, add_generation_prompt=True, enable_thinking=False)
    ids = tok(text, return_tensors="pt", add_special_tokens=False).to(device)
    probs = torch.softmax(model.lm_head(model.model(**ids).last_hidden_state[0, -1]).float(), dim=-1)
    y, n = probs[yes_ids].sum().item(), probs[no_ids].sum().item()
    return y / max(y + n, 1e-9), ids["input_ids"].shape[1]


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        self.reply(200, dict(ok=True, judge=judge)) if self.path == "/health" else self.reply(404, dict(error="not found"))

    def do_POST(self):
        if self.path != "/judge": return self.reply(404, dict(error="not found"))
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            t0 = time.time(); p, n = p_review(body["system"], body["prompt"])
            self.reply(200, dict(p=p, ms=round((time.time() - t0) * 1000), tokens=n, judge=judge))
        except Exception as e:
            self.reply(400, dict(error=str(e)[:200]))

    def log_message(self, *args): pass


p_review("warm up", "Answer yes or no.")  # the first pass on a new prompt length is slow; pay for one before serving
print(f"{judge} on {device}, adapters {a.adapters}, listening on http://127.0.0.1:{a.port}", flush=True)
HTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
