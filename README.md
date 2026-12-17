# Dark Factory — Exposure Track (`dark-factory-toy-test`)

Working through the **Exposure** challenge in a multi-agent workflow (`planner`, `builder`, `ui-agent`, and `checker`) running on Windows + WSL2 Ubuntu with Docker and `harness`.

## Current Status

- **Stage 1:** Done and passing in isolated `harness` runs.
- **Stage 2:** Done and passing in isolated `harness` runs (`highest contiguous stage: 2`), including real Stage-1 export import compatibility (`POST /_test/import` mapping missing `ecosystem` on package-bearing records to `plain`), full acceptance checks, and headless browser dashboard verification.
- **Stage 3:** Starting next based on `spec/stage-3.md` (`requires`, `via`, dependency/slot plan rules, `as_of` queries, Stage-2 export import, and starting policy).

## Workflow & Verification

- Agents plan, implement, and verify changes inside `C:\exposure-result` (`stage-1/`, `stage-2/`, etc.), while isolated checks run via the challenge `harness` from WSL2.
- Working/test artifacts and scratch runs stay outside the tracked stages so the repo stays clean.
- Verified milestones are pushed to `main` as checkpoints before moving on to the next stage.
