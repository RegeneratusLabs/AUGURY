#!/usr/bin/env python3
"""AUGURY — serve_augury.py

Minimal OpenAI-compatible server for the tuned AUGURY model at
`/workspace/runs/merged` (MiniCPM-V 4.7 1B with the LoRA already merged in).

Why this exists instead of llama.cpp: llama.cpp has no `minicpmv4_7`
architecture, so GGUF export is not possible. The merged weights are served
straight through transformers (which is the only implementation of that
architecture), behind the same `/v1/chat/completions` shape the eval scripts
already speak. That keeps one serving path and no second model format.

Endpoints
    GET  /health                -> {"status": "ok", "ready": bool, "busy": bool}
    POST /v1/chat/completions   -> {"choices": [{"message": {"role", "content"}}]}

`POST` body: {"messages": [...], "max_tokens": int}. Each message `content` may
be a string or a list of items:

    {"type": "text", "text": "..."}
    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}

Image items are decoded to PIL and kept in the user turn, so the chat template
emits `<|image_pad|>` where the picture belongs and the processor expands it into
the patch grid. Generation is greedy (this is an eval harness, not a chat toy).

Requires transformers >= 5.18 — 4.57.x does not know `minicpmv4_7` (llama.cpp's
requirements.txt silently downgrades it; reinstall before running).

Usage
    source /venv/main/bin/activate
    python scripts/serve_augury.py --port 8081
    curl -s http://127.0.0.1:8081/health
"""
from __future__ import annotations

import os

# Must precede the transformers import: the image processor reads this when it
# is constructed, and 4x is the grid the adapter was trained with.
os.environ.setdefault("DOWNSAMPLE_MODE", "4x")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import argparse  # noqa: E402
import base64  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

import torch  # noqa: E402
from PIL import Image  # noqa: E402
from transformers import AutoModelForImageTextToText, AutoProcessor  # noqa: E402

MAX_NEW_TOKENS = 1024
DEFAULT_MAX_NEW_TOKENS = 256

STATE: dict = {
    "model": None,
    "processor": None,
    "path": "",
    "ready": False,
    "lock": threading.Lock(),
}


def load_image(src: str) -> Image.Image:
    """Decode a data: URL or bare base64 string into an RGB PIL image."""
    if not isinstance(src, str) or not src:
        raise ValueError("image_url must be a non-empty string")
    if src.startswith("data:"):
        src = src.split(",", 1)[1]
    return Image.open(io.BytesIO(base64.b64decode(src))).convert("RGB")


def build_messages(payload: dict) -> tuple[list[dict], list[Image.Image]]:
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    out: list[dict] = []
    images: list[Image.Image] = []
    for msg in messages:
        role = msg.get("role") or "user"
        content = msg.get("content")
        if not isinstance(content, list):
            out.append({"role": role, "content": content or ""})
            continue
        items: list[dict] = []
        for item in content:
            if item.get("type") == "image_url" or "image_url" in item:
                url = item.get("image_url")
                if isinstance(url, dict):
                    url = url.get("url")
                images.append(load_image(url))
                items.append({"type": "image"})
            else:
                items.append({"type": "text", "text": item.get("text") or ""})
        out.append({"role": role, "content": items})
    return out, images


def generate(payload: dict) -> dict:
    proc, model = STATE["processor"], STATE["model"]
    messages, images = build_messages(payload)
    max_new = max(1, min(int(payload.get("max_tokens") or DEFAULT_MAX_NEW_TOKENS),
                         MAX_NEW_TOKENS))

    t0 = time.perf_counter()
    text = proc.apply_chat_template(messages, tokenize=False,
                                    add_generation_prompt=True)
    if images:
        inputs = proc(text=text, images=images, return_tensors="pt")
    else:
        inputs = proc(text=text, return_tensors="pt")
    inputs = {k: (v.to("cuda") if torch.is_tensor(v) else v)
              for k, v in dict(inputs).items()}
    prompt_len = int(inputs["input_ids"].shape[-1])

    with torch.inference_mode():
        out = model.generate(**inputs, max_new_tokens=max_new, do_sample=False)

    ids = out[0][prompt_len:].tolist()
    tokenizer = getattr(proc, "tokenizer", None)
    if tokenizer is not None:
        answer = tokenizer.decode(ids, skip_special_tokens=True)
    else:
        answer = proc.decode(ids, skip_special_tokens=True)

    elapsed = time.perf_counter() - t0
    print(f"[chat] images={len(images)} prompt={prompt_len} new={len(ids)} "
          f"{elapsed:.2f}s", flush=True)
    return {"text": answer.strip(), "prompt_tokens": prompt_len,
            "completion_tokens": len(ids)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # keep the tmux log readable
        pass

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/health", "/healthz"):
            self._json(200, {"status": "ok", "ready": STATE["ready"],
                             "busy": STATE["lock"].locked(),
                             "model": STATE["path"]})
            return
        self._json(404, {"error": {"message": f"no route {path}"}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path != "/v1/chat/completions":
            self._json(404, {"error": {"message": f"no route {path}"}})
            return
        if not STATE["ready"]:
            self._json(503, {"error": {"message": "model still loading"}})
            return
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            payload = json.loads(raw or b"{}")
            with STATE["lock"]:
                result = generate(payload)
        except ValueError as exc:
            self._json(400, {"error": {"message": str(exc)}})
            return
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"error": {"message": f"{type(exc).__name__}: {exc}"}})
            return
        self._json(200, {
            "object": "chat.completion",
            "model": STATE["path"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant",
                                     "content": result["text"]}}],
            "usage": {"prompt_tokens": result["prompt_tokens"],
                      "completion_tokens": result["completion_tokens"],
                      "total_tokens": (result["prompt_tokens"]
                                       + result["completion_tokens"])},
        })


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="/workspace/runs/merged")
    ap.add_argument("--port", type=int, default=8081)
    args = ap.parse_args()
    STATE["path"] = args.model

    print(f"loading processor from {args.model}", flush=True)
    STATE["processor"] = AutoProcessor.from_pretrained(args.model,
                                                       trust_remote_code=True)
    print("loading model (bf16, cuda)", flush=True)
    STATE["model"] = AutoModelForImageTextToText.from_pretrained(
        args.model, trust_remote_code=True, dtype=torch.bfloat16,
        device_map="cuda")
    STATE["model"].eval()
    STATE["ready"] = True
    print(f"ready on http://127.0.0.1:{args.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
