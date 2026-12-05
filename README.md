# Grout — Bridge Inspection Triage Agent

**Team Grout** · Grok Bot Hackathon: Massachusetts Infrastructure · Track 2: Bridges · Dec 5, 2026

MassDOT has more bridges needing repair than money, and a backlog of inspection reports that nobody has time to read. Grout reads them. It joins every report finding to the official NBI ratings, 30 years of rating history, NOAA floods, 2026 MassDOT bid prices, open work orders and crew calendars. The output is one ranked list that says **which bridge first, why, what it costs, and who can fix it when**. Every number links back to the file and page it came from.

## What it found in the hackathon data

- **5 bridges need action now.** Example: A-13-001 (Route 112 over Clesson Brook, Ashfield). The post-flood special inspection on Aug 7, 2026 found the west abutment footing undermined up to 2 ft deep. The NBI file still rates the bridge 6, "satisfactory".
- **7 reports disagree with the official ratings.** Example: B-16-061 (I-90 WB over Parsons St, 66,000 vehicles/day) has 100% bottom-flange section loss on fascia beam 1, but superstructure is still rated 5. B-16-081's report says a load posting is required, yet NBI shows the bridge open with no posting.
- **Possible data-entry errors get flagged, not scored.** Example: graffiti marked "Immediate" urgency on B-16-586. Grout doesn't let it raise the score. It asks someone to confirm with the inspector.
- **51 water crossings have flooded since their last inspection.** Grout recommends a post-flood scour check for each.
- **Planning-level repair backlog: $22.4M** for the 60 bridges with reports. It's built line by line from report quantities × 2026 MassDOT pay items.
- **Winter rules are respected.** Deck and joint work can't be scheduled Dec 1 – Mar 31, so it goes to April. Structural and immediate work goes to the district's on-call contractor.

## Every document in the data pack is imported (129 files)

| Group | Files | What Grout does |
|---|---|---|
| Simulated inspection reports | 61 + 29 prior | Parses deficiency tables, ratings, recommendations page by page; compares cycles for growth |
| Real town inspection reports | 9 | Reads ratings and the inspector's item-by-item remarks (7 of them match bridges in the 200) |
| Scanned reports | 10 | OCR (tesseract) every page and checks the text against the digital copy: 36/36 findings recognised |
| Bid tabulations, handbook, coding guide, Small Bridge Program, schedule templates, town assessment | 10 | Prices, severity/urgency codes, eligibility flags, replacement timeline (~44 months to construction NTP) |
| Data tables (NBI, history, elements, storms, work orders, crews, projects, unit costs, statewide stretch files) | 10 | Joined on structure number; statewide files kept for a scale test |

The dashboard's footer lists every file and what was done with it.

## Risk score (0–100, fully explained in the UI)

| Component | Points | Source |
|---|---|---|
| Condition: lowest rating on record (newer report beats 2025 NBI) | 30 | NBI items 58–62, inspection reports |
| Report findings: worst severity × urgency | 25 | Parsed deficiency tables |
| Deterioration: rating drop per decade since 2015 | 15 | NBI history 1992–2025 |
| Consequence: traffic, trucks, detour length | 15 | NBI items 29, 109, 19 |
| Hydraulic: scour code + floods since last inspection | 10 | NBI item 113, NOAA Storm Events |
| Status: posted, shored, temporary, closed | 5 | NBI item 41 |

**Safety overrides.** Any Immediate finding of Moderate severity or worse sets a floor of 90. Any Critical finding sets a floor of 80. An inspector's urgency call is never outranked by arithmetic.

## Run it

```bash
# needs python3, pandas, numpy, poppler-utils (pdftotext), tesseract (for the scanned reports)
git clone https://github.com/Enlaye/Grokathon.git
./run.sh ../Grokathon/data/bridges     # writes web/data.js and build/bridges_ranked.csv
open web/index.html                    # no server needed
```

## Layout

```
pipeline/parse_reports.py   PDF → findings (page-level, with source file + page)
pipeline/parse_public_and_scans.py  real town reports, OCR of scans, reference documents
pipeline/build.py           joins, scoring, flags, costs, crew scheduling → web/data.js
web/index.html              dashboard (ranked list + bridge file + methodology)
build/bridges_ranked.csv    flat export of the ranking
```

## Limits (said out loud)

- Costs are planning-level. Where no 2026 bid item matches, the rate is an assumption, and the UI labels it.
- Real town reports have no severity column, so Grout treats remarks that mention section loss, undermining or severe loss as Severe/ASAP and flags them for review.
- "Past due" inspections are judged against the data on file. MassDOT may have inspected since.
- Hackathon exercise on public and simulated data. Not an official MassDOT inspection or work order.
