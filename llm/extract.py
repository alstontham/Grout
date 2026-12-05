"""Extract structured findings from inspection report PDFs with Grok.

    .venv/bin/python llm/extract.py --sample            # 3 reports: routine, post-flood special, scanned
    .venv/bin/python llm/extract.py --all               # every report in data/bridges/docs
    .venv/bin/python llm/extract.py FILE.pdf [FILE...]  # specific reports
    add --dry-run to see pages, estimated tokens and cost without calling the API
    add --force to re-extract even if a cached result exists

Text PDFs are sent as page-marked text. Scanned PDFs (no text layer) are sent as page images to the vision model.
Results are cached in output/extractions/<report>.json, keyed by the PDF's SHA-256 and the prompt version, so an
unchanged report is never paid for twice. Each result stores the page text that was sent, so the deterministic
checks (llm/checks.py) can verify every quote against the source.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pypdf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from grok_client import CONFIG, GrokError, chat, estimate_cost  # noqa: E402
from prompts import EXTRACTION_SCHEMA, EXTRACTION_SYSTEM, EXTRACTION_VERSION  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "data" / "bridges" / "docs"
OUT = ROOT / "output" / "extractions"
SAMPLE = [
    DOCS / "SIMULATED_inspection_reports" / "B-16-017_4X2_Boston_routine_2023-11-21.pdf",
    DOCS / "SIMULATED_inspection_reports" / "A-13-001_0KB_Ashfield_special_2026-08-07.pdf",
    DOCS / "SIMULATED_scanned" / "A-13-014_0FN_Ashfield_routine_2023-07-25_SCANNED.pdf",
]
IMAGE_TOKENS_ESTIMATE = 1500  # rough per page image; used only for the dry-run estimate


def load_pdf(path: Path) -> dict:
    reader = pypdf.PdfReader(str(path))
    pages = [{"n": i, "text": (p.extract_text() or "").strip()} for i, p in enumerate(reader.pages, 1)]
    is_scan = sum(len(p["text"]) for p in pages) < 200
    if is_scan:
        for p, page in zip(pages, reader.pages):
            imgs = []
            for im in page.images:
                buf = io.BytesIO()
                im.image.convert("L").save(buf, format="JPEG", quality=85)
                imgs.append(base64.b64encode(buf.getvalue()).decode())
            p["images_b64"] = imgs
    return {"pages": pages, "is_scan": is_scan}


def build_messages(path: Path, doc: dict) -> list[dict]:
    header = f"Report file: {path.name}\n"
    if not doc["is_scan"]:
        body = "\n\n".join(f"=== PAGE {p['n']} ===\n{p['text']}" for p in doc["pages"])
        return [{"role": "system", "content": EXTRACTION_SYSTEM},
                {"role": "user", "content": header + "\n" + body}]
    parts: list[dict] = [{"type": "text", "text": header + "This report is a scanned image. Pages follow in order."}]
    for p in doc["pages"]:
        for img in p.get("images_b64", []):
            parts.append({"type": "text", "text": f"=== PAGE {p['n']} ==="})
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img}", "detail": "high"}})
    return [{"role": "system", "content": EXTRACTION_SYSTEM}, {"role": "user", "content": parts}]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cache_path(path: Path) -> Path:
    return OUT / f"{path.stem}.json"


def extract(path: Path, force: bool = False, dry_run: bool = False) -> dict | None:
    digest = sha256(path)
    cp = cache_path(path)
    if cp.exists() and not force:
        cached = json.loads(cp.read_text())
        if cached.get("source_sha256") == digest and cached.get("prompt_version") == EXTRACTION_VERSION and cached.get("result"):
            print(f"  cached   {path.name}")
            return cached
    doc = load_pdf(path)
    role = "vision" if doc["is_scan"] else "extraction"
    model = CONFIG["models"][role]
    if dry_run:
        chars = sum(len(p["text"]) for p in doc["pages"]) + len(EXTRACTION_SYSTEM)
        images = sum(len(p.get("images_b64", [])) for p in doc["pages"])
        est_in = chars // 4 + images * IMAGE_TOKENS_ESTIMATE
        est = estimate_cost(model, {"prompt_tokens": est_in, "completion_tokens": 2000})
        print(f"  dry-run  {path.name}: {len(doc['pages'])} pages, {'scan, ' + str(images) + ' images' if doc['is_scan'] else 'text'}, "
              f"~{est_in:,} input tokens, ~${est:.3f} on {model}")
        return {"dry_run": True, "est_cost": est or 0}

    resp = chat(build_messages(path, doc), task=f"extract:{path.name}", model_role=role,
                prompt_version=EXTRACTION_VERSION, schema=EXTRACTION_SCHEMA, schema_name="inspection_report")
    record = {
        "source_file": str(path.relative_to(ROOT)),
        "source_label": path.parent.name.split("_")[0],  # PUBLIC or SIMULATED
        "source_sha256": digest,
        "is_scan": doc["is_scan"],
        "prompt_version": EXTRACTION_VERSION,
        "model": resp["model"],
        "temperature": CONFIG["temperature"],
        "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "usage": resp["usage"],
        "est_cost_usd": estimate_cost(CONFIG["models"][role], resp["usage"]),
        "result": resp["parsed"],
        "raw_if_unparsed": None if resp["parsed"] else resp["content"][:5000],
        # Text sent to the model, kept so every quote can be checked against the source.
        "pages_text": {str(p["n"]): p["text"] for p in doc["pages"]},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps(record, indent=1))
    n = len((resp["parsed"] or {}).get("findings", []))
    print(f"  done     {path.name}: {n} findings, {resp['usage'].get('prompt_tokens', '?')} in / "
          f"{resp['usage'].get('completion_tokens', '?')} out tokens, ~${record['est_cost_usd'] or 0:.3f}"
          + ("" if resp["parsed"] else "  [OUTPUT NOT VALID JSON: see raw_if_unparsed]"))
    return record


def main(argv: list[str]) -> None:
    force, dry = "--force" in argv, "--dry-run" in argv
    args = [a for a in argv if not a.startswith("--")]
    if "--sample" in argv:
        files = SAMPLE
    elif "--all" in argv:
        files = sorted(DOCS.glob("*/*.pdf"))
    elif args:
        files = [Path(a).resolve() for a in args]
    else:
        print(__doc__)
        return
    print(f"{'Estimating' if dry else 'Extracting'} {len(files)} report(s) with prompt {EXTRACTION_VERSION}")
    total, failed = 0.0, []
    for f in files:
        try:
            r = extract(f, force=force, dry_run=dry)
            total += (r or {}).get("est_cost", 0) if dry else 0
        except GrokError as e:
            failed.append(f.name)
            print(f"  FAILED   {f.name}: {e}")
            if "not set" in str(e):
                break
    if dry:
        print(f"Estimated total: ~${total:.2f}")
    if failed:
        print(f"{len(failed)} failed. Fix the error above and re-run; finished reports are cached.")
    else:
        print("Next: python3 llm/checks.py")


if __name__ == "__main__":
    main(sys.argv[1:])
