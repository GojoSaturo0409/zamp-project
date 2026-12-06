"""LLM client for the assignment. Use ONLY this client for model calls;
the scorer reads spend from it. Thread-safe, so you may call it from threads.

    text = llm.complete("Who paid?", model="anthropic/claude-haiku-5.5", max_tokens=200)
    text = llm.complete("Read this payment advice", model="openai/gpt-6-luna",
                        images=["data/remittances/x.jpg"])

Allowed models (all accept images): see MODELS.
"""

import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request

# name -> fallback USD per 1M tokens (in, out), used only if OpenRouter omits the cost
MODELS = {
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    "openai/gpt-6-luna": (0.10, 0.50),
    "z-ai/glm-5.3-flash": (0.15, 0.50),
}
URL = "https://openrouter.ai/api/v1/chat/completions"


class BudgetExceeded(RuntimeError):
    pass


class LLM:
    def __init__(self, api_key=None, cap_usd=0.50, cache_path=None):
        """cache_path: optional JSONL file. An identical request is answered from it for
        free; spent_usd still counts its original cost (so scores stay honest), while
        billed_usd counts only what was actually paid."""
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        self.cap_usd = cap_usd
        self.spent_usd = 0.0
        self.billed_usd = 0.0
        self.cache_path = cache_path
        self._cache = {}
        if cache_path and os.path.exists(cache_path):
            with open(cache_path) as f:
                for line in f:
                    row = json.loads(line)
                    self._cache[row["k"]] = row
        self.calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self._lock = threading.Lock()

    def complete(self, prompt, model="anthropic/claude-haiku-5.5", max_tokens=512, system=None, json_mode=False,
                 temperature=0.0, images=None):
        """prompt: str or list of chat messages. images: optional list of image file
        paths, attached to the (last) user message. Returns the reply text."""
        if model not in MODELS:
            raise ValueError(f"model must be one of {list(MODELS)}")
        if not self.api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not set")
        with self._lock:
            if self.spent_usd >= self.cap_usd:
                raise BudgetExceeded(f"spent ${self.spent_usd:.4f} of ${self.cap_usd}")
        msgs = prompt if isinstance(prompt, list) else [{"role": "user", "content": prompt}]
        if images:
            parts = [{"type": "text", "text": msgs[-1]["content"]}]
            for path in images:
                with open(path, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            msgs = msgs[:-1] + [{"role": "user", "content": parts}]
        if system:
            msgs = [{"role": "system", "content": system}] + msgs
        pin, pout = MODELS[model]
        body = {"model": model, "messages": msgs, "max_tokens": max_tokens,
                "temperature": temperature, "usage": {"include": True}}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        k = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        hit = self._cache.get(k)
        if hit:
            text, tin, tout, cost = hit["text"], hit["tin"], hit["tout"], hit["cost"]
        else:
            data = self._post(body)
            usage = data.get("usage") or {}
            tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
            cost = usage.get("cost")
            if cost is None:
                cost = (tin * pin + tout * pout) / 1e6
            text = data["choices"][0]["message"]["content"] or ""
        with self._lock:
            self.spent_usd += cost
            self.calls += 1
            self.tokens_in += tin
            self.tokens_out += tout
            if not hit:
                self.billed_usd += cost
                if self.cache_path:
                    row = {"k": k, "text": text, "tin": tin, "tout": tout, "cost": cost}
                    self._cache[k] = row
                    with open(self.cache_path, "a") as f:
                        f.write(json.dumps(row) + "\n")
        return text

    def _post(self, body, retries=4):
        req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503) and attempt < retries:
                    time.sleep(1.5 * 2 ** attempt)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                if attempt < retries:
                    time.sleep(1.5 * 2 ** attempt)
                    continue
                raise

    def summary(self):
        return {"calls": self.calls, "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "spent_usd": round(self.spent_usd, 5), "billed_usd": round(self.billed_usd, 5)}
