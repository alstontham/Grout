"""Local server for the Grout dashboard: serves web/ and adds the actions a static page can't do.

    ./serve.sh                 # or: python3 pipeline/server.py [port]   (default 8000)

Endpoints (localhost only):
  GET  /api/health                 -> {"ok": true, "llm": bool}   the page uses this to switch on review buttons
  POST /api/review  {finding_id, decision: approve|reject, by, note}
                                   -> logs to review/decisions.jsonl, then re-runs checks, the risk model and the
                                      dashboard build, so the ranking updates immediately
  POST /api/step    {id, step: flags|score|cost|crew|signoff, decision: approve|edit|reject, by, note, value}
                                   -> logs to review/steps.jsonl (audit trail), rebuilds the dashboard data; does not
                                      change the model's score or rank
  POST /api/explain {id}           -> Grok plain-English explanation, numbers checked against the model's facts
  POST /api/ask     {question}     -> Grok writes one read-only SQL query; the database answers

The API key is read from XAI_API_KEY in the environment of whoever starts the server. It never reaches the page.
Binds to 127.0.0.1 only: this is a single-user demo, not a multi-user deployment (no login).
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
from contextlib import redirect_stdout
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "llm"), str(ROOT / "bridge_risk"), str(ROOT / "pipeline")]

import ask as ask_mod  # noqa: E402
import build_dashboard  # noqa: E402
import checks  # noqa: E402
import explain as explain_mod  # noqa: E402
import review  # noqa: E402
import run as run_model  # noqa: E402
import steps as steps_mod  # noqa: E402
from grok_client import GrokError  # noqa: E402

LOCK = threading.Lock()  # one rebuild at a time
FID = re.compile(r"^F-[0-9a-f]{10}$")
MAX_BODY = 20_000


def rebuild() -> str:
    """Re-run checks -> risk model -> dashboard data. Returns the console output (for the server log)."""
    buf = io.StringIO()
    argv = sys.argv
    sys.argv = [argv[0]]  # the scripts read flags from argv
    try:
        with redirect_stdout(buf):
            checks.main()
            run_model.main()
            build_dashboard.main()
    finally:
        sys.argv = argv
    return buf.getvalue()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT / "web"), **kw)

    def end_headers(self):
        # data.js changes after every decision: never let the browser cache it
        if self.path.split("?")[0].endswith("data.js"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("Request too large.")
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def do_GET(self):
        if self.path == "/api/health":
            return self._json(200, {"ok": True, "llm": bool(os.environ.get("XAI_API_KEY", "").strip())})
        return super().do_GET()

    def do_POST(self):
        # Same-origin only: refuse requests a different website might send to this local server.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and origin not in (f"http://{host}",):
            return self._json(403, {"error": "Cross-origin request refused."})
        try:
            data = self._body()
            if self.path == "/api/review":
                fid = str(data.get("finding_id", ""))
                if not FID.match(fid):
                    raise ValueError("Bad finding id.")
                with LOCK:
                    entry = review.record_decision(fid, str(data.get("decision", "")), str(data.get("by", "")),
                                                   str(data.get("note", "")))
                    log = rebuild()
                print(log, file=sys.stderr)
                return self._json(200, {"ok": True, "decision": entry["decision"], "by": entry["by"], "at": entry["at"]})
            if self.path == "/api/step":
                sid = str(data.get("id", ""))
                if not re.match(r"^[A-Z0-9]{9,15}$", sid):
                    raise ValueError("Bad bridge id.")
                step = str(data.get("step", ""))
                if step == "signoff" and str(data.get("decision", "")) == "approve":
                    scores = json.loads((ROOT / "output" / "risk_scores.json").read_text())["bridges"]
                    if not any(x["structure_number"] == sid for x in scores):
                        raise ValueError("Unknown bridge.")
                    done = steps_mod.latest_steps().get(sid, {})
                    missing = [steps_mod.STEP_NAMES[k] for k in ("flags", "score", "cost", "crew") if k not in done]
                    pend = [r for r in review.load().values() if r.get("structure_number") == sid
                            and r.get("report_status") == "current" and r.get("decision") == "pending"]
                    if missing or pend:
                        raise ValueError("Sign-off needs every step reviewed first: " +
                                         ", ".join(missing + ([f"{len(pend)} pending finding(s)"] if pend else [])))
                with LOCK:
                    entry = steps_mod.record_step(sid, step, str(data.get("decision", "")), str(data.get("by", "")),
                                                  str(data.get("note", "")), str(data.get("value", "")))
                    with redirect_stdout(io.StringIO()):
                        build_dashboard.main()
                return self._json(200, {"ok": True, **entry})
            if self.path == "/api/explain":
                sid = str(data.get("id", ""))
                scores = json.loads((ROOT / "output" / "risk_scores.json").read_text())["bridges"]
                b = next((x for x in scores if x["structure_number"] == sid), None)
                if not b:
                    raise ValueError("Unknown bridge.")
                cache_path = explain_mod.CACHE
                with LOCK:
                    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
                    e = explain_mod.explain(b, cache)
                    cache_path.write_text(json.dumps(cache, indent=1))
                    with redirect_stdout(io.StringIO()):
                        build_dashboard.main()  # so the explanation survives a page reload
                return self._json(200, {k: e[k] for k in ("text", "label", "source", "unsupported_numbers")})
            if self.path == "/api/ask":
                q = str(data.get("question", "")).strip()
                if not 3 <= len(q) <= 500:
                    raise ValueError("Ask a question of 3 to 500 characters.")
                return self._json(200, ask_mod.answer(q))
            return self._json(404, {"error": "Unknown endpoint."})
        except (ValueError, json.JSONDecodeError) as e:
            return self._json(400, {"error": str(e)})
        except GrokError as e:
            return self._json(502, {"error": str(e).splitlines()[0]})

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else ""):
            super().log_message(fmt, *args)


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 8000))
    print(rebuild(), file=sys.stderr)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    llm = "on" if os.environ.get("XAI_API_KEY", "").strip() else "off (set XAI_API_KEY to enable explain/ask)"
    print(f"Grout dashboard: http://127.0.0.1:{port}  ·  review on  ·  Grok {llm}", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
