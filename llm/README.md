# LLM layer (Grok)

The LLM reads and explains. It never decides the ranking. Code checks everything it produces, and nothing it extracts reaches the risk score until an engineer approves it.

```
inspection PDFs ──Grok──> findings (JSON, with quotes and page numbers)
                              │
                      checks.py (code, no AI): is the quote really in the PDF? which bridge?
                              │  rating vs NBI, compared with dates; superseded reports set aside
                              ▼
                      review queue ──engineer approves / rejects (name + reason, logged)──┐
                                                                                         ▼
                                            bridge_risk/run.py: approved findings raise severity or
                                            trigger the Immediate tier, with a citation
```

## Setup

1. Get a key at **console.x.ai** and set it (it's never stored in code, config or chat). In Terminal, run this, then paste your key when asked (nothing shows while you paste):
   ```bash
   read -s "k?Paste your xAI key, then press Return: " && echo "export XAI_API_KEY=\"$k\"" >> ~/.zshrc && unset k && chmod 600 ~/.zshrc && echo " Saved."
   ```
2. Open a new terminal, then check the key and model ids:
   ```bash
   .venv/bin/python llm/grok_client.py --check
   ```
   If a model shows NOT AVAILABLE, run `--list-models` and update `llm/llm_config.json`.

`.venv` has `pypdf` and `pillow` for reading PDFs. Only `extract.py` and `eval_extraction.py` need it; everything else runs on plain `python3`.

## Workflow

| Step | Command | Cost |
|---|---|---|
| Estimate | `.venv/bin/python llm/extract.py --all --dry-run` | free (~$1.83 for all 109 reports) |
| Try 3 reports (routine, post-flood, scan) | `.venv/bin/python llm/extract.py --sample` | ~$0.07 |
| Accuracy vs ground truth | `.venv/bin/python llm/eval_extraction.py --score` | free |
| All reports | `.venv/bin/python llm/extract.py --all` | ~$2, cached afterwards |
| Check the output | `python3 llm/checks.py` | free |
| Review | `python3 llm/review.py list`, `show F-…`, `approve F-… --by "Name"`, `reject F-… --by "Name" --note "why"` | free |
| Re-rank | `python3 bridge_risk/run.py` | free |
| Explain a rank | `python3 llm/explain.py B-16-017/4WY` or `--top 5` | < 1¢ each |
| Ask a question | `python3 llm/ask.py "Which posted bridges in Western MA cross water?"` | < 1¢ each |

## Guardrails (what to show the judges)

| Risk | Guard |
|---|---|
| Invented findings | Every finding carries a verbatim quote and page. `checks.py` looks for the quote in the PDF text: `verified`, `wrong_page`, `approximate` or `not_found`. Scans can't be machine-checked, so they're marked for a visual check, and approving one needs a note. |
| Wrong bridge | The bridge is matched on BR. DEPT. NO. + BIN from the report text, cross-checked with the filename. Conflicts are flagged. |
| Stale or conflicting ratings | Report ratings are compared with the NBI record *by date*: a newer report that's worse means the NBI may be out of date; the same month with a different value means an extraction or coding error. |
| Old reports | Findings from a report superseded by a newer routine inspection, or a scanned copy of a text report, are kept but not queued. |
| AI changing the ranking | Only approved findings count. Approval needs a name; rejection needs a reason. `review/decisions.jsonl` is append-only and stores a snapshot of each decided finding. |
| Made-up numbers in explanations | Grok sees only the model's own facts. Any number in its text that isn't in those facts gets the text rejected, and a template is used instead. Explanations are labelled "AI-generated summary: verify before use". |
| AI answering questions from memory | Q&A only writes SQL, shown in full. The database answers. The query runs read-only: the file is opened read-only, an authorizer allows reads only, there's a time limit and a 200-row cap. |
| Can't reproduce a result | Temperature 0. Every call is logged in `output/llm_log.jsonl` (model, prompt version, input hash, tokens, cost), never with the key. Each extraction stores the PDF's SHA-256 and prompt version. |
| Changing models | All calls go through `grok_client.py`; models are set in `llm_config.json`. An agency can use whichever model its procurement allows. |

## Tested without the API

`eval_extraction.py --mock` writes the regex ground truth as extractions, so the whole pipeline can run offline (`checks.py --dir output/mock_extractions`). On that data:
- All 383 quotes verified. Fabricated quotes, wrong pages and typos are caught.
- 16 rating differences found. 3 are reports *newer* than the NBI showing worse ratings (A-13-001 Ashfield post-flood: substructure 6→4, channel 6→3; B-16-117 Boston special: substructure 6→4). 1 is a same-month conflict (W-09-009 culvert 3 vs 7).
- 76 findings from superseded reports or scanned duplicates were set aside; 307 were queued.
- Approving the A-13-001 post-flood scour finding moved that bridge from rank 101 to rank 4, in the Immediate tier, with the citation and approver shown. (The test approval was removed afterwards.)

The live Grok run hasn't been done yet: it needs your key.

## Known limits

- The explanation number check catches invented numbers, not a real number put in the wrong place (e.g. a rating from another component). Hence the "verify" label.
- The public reports (8–28 pages) are real-world layouts with no ground truth. Their form-page ratings don't survive text extraction, so expect null ratings there and rely on the narrative findings.
- Model ids and prices in `llm_config.json` come from third-party guides (Dec 2026). Confirm with `--check`.
