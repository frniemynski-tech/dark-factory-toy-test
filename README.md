# Dark Factory — Exposure Track (`dark-factory-toy-test`)

Completed **Exposure** challenge submission (`FastAPI` + `SQLite` WAL + `Docker`) built with a 4-agent BAND Desktop workflow (`planner`, `builder`, `ui_agent`, and `checker`) running on Windows + WSL2 Ubuntu with Docker and `harness`, under a self-imposed **$5 token budget** (Team: `Frynk_onepersonteam`, solo builder).

## Final Status (`exp-s4-try27`, commit `4f2f3eb`)

- **Stage 1:** Done and passing autonomously (`8/8`) in isolated `harness` runs.
- **Stage 2:** Done and passing autonomously (`12/12`), including Stage-1 export/import compatibility (`POST /_test/import` mapping missing `ecosystem` on package-bearing records to `plain`), multi-ecosystem versioning, shared-slot upgrades, and browser dashboard verification.
- **Stage 3:** Done and passing autonomously (`6/6`), covering `requires`, `via`, dependency/slot plan rules, `as_of` historical queries, and Stage-2 export/import compatibility.
- **Stage 4:** `5/6` passing autonomously (`31/32` overall within the $5 budget) via `stage4_engine.py` (amendments, withdrawals, late `exploited` flags, late scans, risk acceptances, and `known` cutoffs). The final failing test (`test_a_small_quarter_with_revisions_adds_up`) was closed manually after the token budget ran out — final isolated run passes **`32/32`** (`highest_contiguous: 4`, `share: 1.0`, zero regressions across Stages 1–3).

## Transparency & Autonomy Disclosure

Stages 1–3 (`26/26`) and 5/6 checks in Stage 4 (`31/32` total) were built and verified autonomously by the BAND factory. Late in Stage 4, a `"Acknowledged / Standing by"` reply loop between `builder` and `checker` burned ~90k context tokens and exhausted the remaining $5 budget and free-tier quotas. Rather than leaving the repo unfinished, I manually fixed the remaining 4 cascading defects in `stage-4/app/service.py` (`1f0e01d`, `37f5279`, `39d3e5b`, `4f2f3eb`) without modifying `stage-1/`–`stage-3/`. Full unmodified BAND session logs (`room.json`, `sessions/`) and a technical post-mortem (`FACTORY.md`) are included. I transparently disclose this intervention and accept disqualification from prize rankings.

## Workflow, Repository & Verification

- Agents planned, implemented, and verified changes inside `C:\exposure-result` (`stage-1/` through `stage-4/`), while isolated checks ran via `python -m harness run --track exposure --stage 4 --mode isolated` from WSL2 Ubuntu.
- Generic role instructions live in `mandates/`; full setup details, cost breakdown, defects caught, and Factory v2 lessons are documented in `FACTORY.md`.
- Working/test artifacts stay outside tracked stages; verified milestones and unmodified session exports (`room.json`, `sessions/`) are committed cleanly on `main`.
