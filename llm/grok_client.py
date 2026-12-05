"""Minimal Grok (xAI) client: OpenAI-compatible chat completions over HTTPS, standard library only.

Every call is logged to output/llm_log.jsonl (model, task, prompt version, input hash, tokens, estimated
cost, temperature). The API key is read from the environment and never logged or printed.

    python llm/grok_client.py --check         # is the key set? can we reach the API?
    python llm/grok_client.py --list-models   # model ids your key can use
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((Path(__file__).resolve().parent / "llm_config.json").read_text())
LOG_PATH = ROOT / "output" / "llm_log.jsonl"


class GrokError(RuntimeError):
    pass


def _key() -> str:
    key = os.environ.get(CONFIG["api_key_env"], "").strip()
    if not key:
        raise GrokError(
            f"{CONFIG['api_key_env']} is not set. Get a key at console.x.ai, then in Terminal run this and paste the "
            "key when asked (nothing shows while you paste):\n"
            f'  read -s "k?Paste your xAI key, then press Return: " && echo "export {CONFIG["api_key_env"]}=\\"$k\\"" '
            ">> ~/.zshrc && unset k && chmod 600 ~/.zshrc && echo \" Saved.\"\n"
            "Then open a new terminal. Don't paste the key into chat or code.")
    return key


def _request(method: str, path: str, body: dict | None = None) -> dict:
    url = CONFIG["base_url"].rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for attempt in range(CONFIG["max_retries"] + 1):
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {_key()}",
            "Content-Type": "application/json",
            "User-Agent": "bridge-risk-hackathon/0.1",
        })
        try:
            with urllib.request.urlopen(req, timeout=CONFIG["timeout_seconds"]) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:800]
            last = GrokError(f"HTTP {e.code} from {path}: {detail}")
            if e.code in (429, 500, 502, 503, 504) and attempt < CONFIG["max_retries"]:
                time.sleep(2 ** attempt * 2)
                continue
            if e.code == 404 or "model" in detail.lower() and e.code == 400:
                last = GrokError(f"{last}\nIf the model id is wrong, run `python llm/grok_client.py --list-models` "
                                 "and update llm/llm_config.json.")
            raise last from None
        except (urllib.error.URLError, TimeoutError) as e:
            last = GrokError(f"Network error calling {path}: {e}")
            if attempt < CONFIG["max_retries"]:
                time.sleep(2 ** attempt * 2)
                continue
    raise last  # type: ignore[misc]


def estimate_cost(model: str, usage: dict) -> float | None:
    p = CONFIG["prices_per_million"].get(model)
    if not p:
        return None
    return round((usage.get("prompt_tokens", 0) * p["input"] + usage.get("completion_tokens", 0) * p["output"]) / 1e6, 5)


def chat(messages: list[dict], *, task: str, model_role: str, prompt_version: str,
         schema: dict | None = None, schema_name: str = "result", max_tokens: int = 8000) -> dict:
    """Send a chat request; return {"content": str, "parsed": dict|None, "usage": {...}, "model": str}."""
    model = CONFIG["models"][model_role]
    body: dict = {"model": model, "messages": messages, "temperature": CONFIG["temperature"],
                  "max_tokens": max_tokens}
    if schema is not None:
        body["response_format"] = (
            {"type": "json_schema", "json_schema": {"name": schema_name, "schema": schema, "strict": True}}
            if CONFIG["use_json_schema"] else {"type": "json_object"})
    input_hash = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()[:16]
    started = time.time()
    resp = _request("POST", "/chat/completions", body)
    content = resp["choices"][0]["message"].get("content") or ""
    usage = resp.get("usage", {})
    parsed = None
    if schema is not None:
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            parsed = None
    LOG_PATH.parent.mkdir(exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "task": task, "model": resp.get("model", model), "prompt_version": prompt_version,
            "temperature": CONFIG["temperature"], "input_sha256_16": input_hash,
            "response_id": resp.get("id"), "usage": usage, "est_cost_usd": estimate_cost(model, usage),
            "seconds": round(time.time() - started, 1), "parsed_ok": parsed is not None if schema else None,
        }) + "\n")
    return {"content": content, "parsed": parsed, "usage": usage, "model": resp.get("model", model)}


def main() -> None:
    if "--list-models" in sys.argv:
        for m in sorted(x["id"] for x in _request("GET", "/models").get("data", [])):
            print(m)
    elif "--check" in sys.argv:
        _key()
        print(f"{CONFIG['api_key_env']} is set.")
        ids = {x["id"] for x in _request("GET", "/models").get("data", [])}
        print(f"API reachable: {len(ids)} models available.")
        for role, m in CONFIG["models"].items():
            print(f"  {role:<12} {m:<14} {'OK' if m in ids else 'NOT AVAILABLE: update llm/llm_config.json'}")
    else:
        print(__doc__)


if __name__ == "__main__":
    try:
        main()
    except GrokError as e:
        sys.exit(str(e))
