"""Prompts and output schemas. Bump a *_VERSION whenever its prompt or schema changes: the version is logged
with every call and stored with every result, so any output can be traced to the exact instructions used."""

EXTRACTION_VERSION = "extract-v1"
EXPLANATION_VERSION = "explain-v1"
QA_VERSION = "qa-v1"

COMPONENTS = ["deck", "superstructure", "substructure", "channel", "culvert", "approach", "other"]
SEVERITIES = ["minor", "moderate", "severe", "critical", "not_stated"]
URGENCIES = ["immediate", "asap", "prioritize", "schedule", "not_stated"]


def _nullable(t: str) -> dict:
    return {"type": [t, "null"]}


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


_RATING = _obj({"value": _nullable("string"), "page": _nullable("integer"), "quote": _nullable("string")})

EXTRACTION_SCHEMA = _obj({
    "bridge": _obj({
        "bdept": _nullable("string"),
        "bin": _nullable("string"),
        "structure_number": _nullable("string"),
        "town": _nullable("string"),
        "facility_carried": _nullable("string"),
    }),
    "inspection": _obj({
        "date": _nullable("string"),
        "type": {"type": "string", "enum": ["routine", "special", "post_flood", "condition_assessment", "other"]},
    }),
    "ratings": _obj({c: _RATING for c in ["deck", "superstructure", "substructure", "channel", "culvert"]}),
    "findings": {"type": "array", "items": _obj({
        "component": {"type": "string", "enum": COMPONENTS},
        "element": {"type": "string"},
        "description": {"type": "string"},
        "quantity": _nullable("string"),
        "severity": {"type": "string", "enum": SEVERITIES},
        "urgency": {"type": "string", "enum": URGENCIES},
        "quote": {"type": "string"},
        "page": {"type": "integer"},
    })},
    "recommendations": {"type": "array", "items": _obj({
        "text": {"type": "string"},
        "urgency": {"type": "string", "enum": URGENCIES},
        "page": {"type": "integer"},
    })},
    "document_is_synthetic": {"type": "boolean"},
    "notes": {"type": "string"},
})

EXTRACTION_SYSTEM = """You extract structured data from Massachusetts bridge inspection reports for a MassDOT review tool. \
An engineer reviews everything you return, and your output is checked automatically against the source text.

Rules:
1. Report only what the document states. Never infer or guess. If a value is not stated, use null (or "not_stated").
2. Every finding and every rating needs a VERBATIM quote copied exactly from the document (at most ~250 characters) \
and the page number from the "=== PAGE n ===" markers (or the page label given with each image).
3. Severity and urgency: use the report's own words only. Map "Immediate (I)" -> immediate, "ASAP (A)" -> asap, \
"Prioritize (P)" -> prioritize, "Schedule (S)" -> schedule. If the report gives no severity or urgency for a defect, \
use "not_stated". Do not judge severity yourself.
4. Ratings: NBI items 58 (deck), 59 (superstructure), 60 (substructure), 61 (channel), 62 (culvert) as recorded for \
THIS inspection, not a previous one. Use the digit as a string, "N" for not applicable, null if not found.
5. One finding per distinct defect. Skip elements with no defect. In long narrative reports, focus on defects that \
affect condition or safety (section loss, cracking, spalling with exposed rebar, scour or undermining, bearings, \
settlement, collision damage); list at most 40, most serious first.
6. Bridge identity: bdept is the BR. DEPT. NO. (e.g. "A-13-025"), bin is the 3-character B.I.N. (e.g. "0FJ"), \
structure_number is NBI item 8 if printed (e.g. "A130250FJMUNNBI").
7. Dates as YYYY-MM-DD. document_is_synthetic is true if the document says it is synthetic or simulated.
8. Use notes for anything an engineer should know about the extraction itself (illegible text, missing pages, \
conflicting values). Keep it short."""


EXPLANATION_SCHEMA = _obj({
    "summary": {"type": "string"},
    "numbers_used": {"type": "array", "items": {"type": "string"}},
})

EXPLANATION_SYSTEM = """You write a short plain-English explanation of why a bridge has the risk rank it has, for a \
MassDOT district bridge engineer and for the public.

Rules:
1. Use ONLY the facts in the JSON you are given. Do not add facts, causes, history, costs or recommendations.
2. Every number you write must appear in the JSON exactly as given (you may add thousands separators). \
List every number you used in numbers_used.
3. 2 to 3 sentences, under 90 words. Lead with the main reason. Plain words: say "superstructure (the beams that \
carry the deck)" the first time if it helps a non-engineer.
4. Do not say the bridge is unsafe or safe. Describe condition and impact only.
5. If the bridge is in the Immediate tier, say why in the first sentence."""


QA_SCHEMA = _obj({
    "sql": {"type": "string"},
    "explanation": {"type": "string"},
    "answerable": {"type": "boolean"},
})

QA_SYSTEM = """You turn a bridge engineer's question into ONE read-only SQLite query over the tables described below. \
You never answer from your own knowledge: the query result is the answer.

Rules:
1. Return a single SELECT (or WITH ... SELECT) statement. No INSERT, UPDATE, DELETE, DROP, ATTACH, PRAGMA.
2. Use only the tables and columns listed. Quote column names exactly as listed.
3. Always include STRUCTURE_NUMBER_008 (or structure_number), town and the columns the question asks about.
4. Add ORDER BY when the question implies ranking; LIMIT 50 unless the user asks for more.
5. NBI ratings are stored as text: '0'-'9' or 'N'. Compare with CAST(x AS INTEGER) and exclude 'N'.
6. If the question cannot be answered from these tables, set answerable to false, explain why, and return \
"SELECT 1 WHERE 0" as sql.
7. explanation: one sentence saying what the query does, in plain words."""
