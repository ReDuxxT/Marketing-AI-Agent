# Deterministic campaign planning agent

## Setup and reproduction

Requires Python 3.10 or newer and only the standard library. From the repository root:

```powershell
python code/main.py
python code/evaluation/main.py
```

The first command reads the supplied CSV, campaign briefs, and SQLite databases, writes the scored `output.csv`, and writes one JSON trace per request in `code/traces/`. If the checkout is elsewhere, use `python code/main.py --root PATH` or set `ORCHESTRATE_ROOT`. The second independently checks all scored rows against the raw source tables and reruns the 37 worked sample requests through the planner.

## How the planner makes decisions

- Applies `as_of` to deliveries, outcome and secondary snapshots, ad limits, completed tests, video segment metrics, and peer records. An ad limit must be both reported and effective by the cutoff. Latest snapshots are selected per delivery and measure. Pending evidence is never treated as a confirmed zero or a passing limit.
- Filters to the request's eligible scopes and campaign ads. It uses the campaign brief, delivery dimensions, signed placement notes, ad copy, supplied asset paths, completed comparison arms, and the exact qualifying event in the request.
- Pools spend, confirmed qualifying outcomes, and secondary numerator/denominator counts by ad and scope. A secondary report shorter than the most common window for that campaign and metric is marked `partial_window`; partial and pending evidence cannot fund a placement.
- Applies the secondary operator, scope and ad caps, remaining unit capacity converted using observed qualifying outcomes per ad dollar, shared caps stated in the request, and the fixed budget. Candidate ordering follows the requested objective and uses stable ID tie breakers. Unsupported spend stays unallocated.
- A `NULL` scope or ad spend cap means no explicit dollar ceiling. The request budget still bounds the plan. A reported remaining unit cap only becomes a spend ceiling when supported observed outcomes per dollar are available; absent that yield, the placement is excluded rather than assigned an invented capacity.
- Cost per outcome sorts upward. Net value is ranked by observed net return per observed dollar so scarce budget goes to the stronger return rate; confirmed outcomes sorts downward. This deterministic allocation preserves the published 37-case worked sample, including cases where total historical net value alone would select a different placement.
- For full-block requests, projects whole outcomes by flooring the signed reservation amount times observed outcomes per observed dollar. Net-value reservations include the signed per-order contribution and request incentive. Fixed overlapping menus are treated as indivisible choices; the explicit counts and combined and market-level secondary rates are checked before choosing.
- Reports both arms of completed comparisons, including tested differences, held-fixed elements, primary results, secondary counts and limit checks. Proposed tests include arms, varied and held-fixed elements, decision rules, available budget, cost when stated, and result timing when a deadline is stated.
- Adds question-specific evidence for funnel counts and relevant audience/placement breakdowns, peer comparability, creative briefs, language fit, placement constraints, pending settlement timing, and one-event or limit-cushion stress checks.

## Evaluation and reproducibility

`code/evaluation/main.py` reads raw SQLite records and `output.csv` independently of the planner for the scored audit. It checks row coverage, JSON structure, cited trace returns and cutoff dates, eligibility, campaign membership, scope/ad/shared caps, remaining unit capacity, primary and secondary metric calculations, passing secondary evidence, cap-aware objective ordering, and budget reconciliation. Its report gives case-specific evidence, ranking, and decision sections. The sample regression separately imports the planner and compares all 37 sample allocations, unallocated amounts, and key metrics against the worked output.

Run the evaluator's controlled fault-injection checks with:

```powershell
python code/evaluation/main.py --selftest
```

The selftest edits temporary CSV copies and verifies that nine planted faults are caught; it leaves the scored `output.csv` untouched.

The latest generated report records 500 PASS, 0 PASS WITH WARNINGS, and 0 FAIL. The sample regression agrees on allocations and unallocated budget for 37/37 requests and on key metrics and limit checks for 37/37. The planner is deterministic for the supplied inputs and Python behavior; it makes no external model calls, so model tokens and cost are zero.

Static image assets were reviewed from contact sheets. This environment did not have `ffmpeg` or `ffprobe` available, so video files could not be frame-extracted for direct visual review. Timestamp bounds and engagement figures come from the supplied video segment records; recommendations avoid asserting unseen frame contents.

Generated submissions and development traces (`output.csv`, `code.zip`, `log.txt`, and per-case traces) are excluded from version control. `requirements.txt` declares no third-party dependencies; `.env.example` contains no credentials.
