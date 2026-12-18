# Stage 4 Plan: Exposure Application

This stage focuses on integrating the components developed in Stages 1-3 and introducing new functionalities as defined by `SPEC_STAGE_4.md`.

## Objectives
- Integrate and validate Stage 1-3 components.
- Implement core features for Stage 4 as per `SPEC_STAGE_4.md`, including amendments, withdrawals, late exploits, and accepted risk management.
- Ensure seamless Stage 3 export/import compatibility for data and advisory states.
- Develop robust Dockerization for deployment.
- Establish comprehensive verification procedures for all new and modified functionalities.

## Modules
- **Advisory Management:** Handle amendments, withdrawals, and late exploit reporting.
- **Exposure Tracking:** Manage real-time exposure calculations considering new scan data and accepted risk.
- **Risk Acceptance:** Implement the logic for accepting risk on exposures until a specified day.
- **Data Import:** Support importing data from Stage 3 exports.
- **API Layer:** Define and expose new API endpoints for advisory and exposure management.
- **Containerization:** Dockerfile for production-ready image, incorporating WSL2 shell rules.

## Key Deliverables
- `PLAN.md` (this document)
- `API_CONTRACT.md`
- `Dockerfile`
- `RUN.md`
- Verified Stage 4 features (amendments, withdrawals, exploits, accepted risk, late scans, past reading, Stage 3 import)
- Stage 3 import compatibility

## Acceptance Criteria
- All Stage 4 features specified in `SPEC_STAGE_4.md` are implemented and pass isolated testing.
- The application builds successfully within a Docker container using the specified WSL2 shell rule.
- The `/health` endpoint returns a success status.
- Stage 3 data can be imported correctly, and `known` and `as_of` parameters for `GET /exposures` and `GET /summary` function as described.
- Amendments, withdrawals, late exploits, and risk acceptances are correctly processed and reflected.
- Code is committed with a 40-character SHA.
