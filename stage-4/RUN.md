
# Stage 4: Exposure Application - Build, Run, and Verification Guide

This document outlines the steps to build, run, and verify the Stage 4 Exposure application.

## Prerequisites

*   **Docker:** Ensure Docker is installed and running.
*   **WSL2:** This build process is designed to be run within a WSL2 environment. Use the `wsl` command to execute shell commands.
*   **Repository Root:** Navigate to the root of the repository (`C:\\exposure-result`).

## Build and Run

1.  **Navigate to Stage 4 Directory:**
    ```bash
    wsl -- Ubuntu -- bash -lc "cd /mnt/c/exposure-result/stage-4 && ls"
    ```

2.  **Build the Docker Image:**
    Build the Docker image from the `Dockerfile` in the `stage-4` directory.
    ```bash
    wsl -- Ubuntu -- bash -lc "cd /mnt/c/exposure-result/stage-4 && docker build -t exposure-app-stage4 ."
    ```

3.  **Run the Docker Container:**
    Run the built image. The container exposes port 5000.
    ```bash
    wsl -- Ubuntu -- bash -lc "cd /mnt/c/exposure-result/stage-4 && docker run -d --name exposure-app-stage4-container -p 5000:5000 exposure-app-stage4"
    ```
    *   `-d`: Run in detached mode.
    *   `--name`: Assign a name to the container.
    *   `-p 5000:5000`: Map host port 5000 to container port 5000.

4.  **Check Container Status:**
    Verify the container is running.
    ```bash
    wsl -- Ubuntu -- bash -lc "docker ps"
    ```

5.  **Access Health Check:**
    Verify the application is healthy.
    ```bash
    wsl -- Ubuntu -- bash -lc "curl http://localhost:5000/health"
    ```

## Verification

The verification process involves running the provided harness against the application.

1.  **Execute Verification Harness:**
    This command will build the image, run it, and execute tests defined in the harness.
    ```bash
    wsl -- Ubuntu -- bash -lc "python -m harness run --track exposure --repo /mnt/c/exposure-result --stage 4 --mode isolated"
    ```

    **Note:** The verification harness requires Python to be installed and accessible in the WSL environment. If `python` is not found, ensure Python 3 is installed in your WSL distribution (e.g., Ubuntu) by running `sudo apt update && sudo apt install python3`.
    Alternatively, manual verification of the API endpoints using `curl` or a similar tool is required.

## Manual API Verification (if harness fails or is unavailable)

You can use `curl` to test the API endpoints. Ensure the Docker container is running.

**Base URL:** `http://localhost:5000/api/v1` (assuming this based on common practice, though not explicitly in contract)
*Note: The provided API contract implies the base URL is `/api/v1` by prefixing endpoints with it, but the Flask app directly serves them. For testing, we'll assume they are directly accessible.*

### Health Check
```bash
curl http://localhost:5000/health
```

### Advisory Management

1.  **Create an Advisory (for testing):**
    ```bash
    curl -X POST http://localhost:5000/advisories \
         -H "Content-Type: application/json" \
         -d '{"id": "adv-123", "day": 20230101, "ranges": [{"introduced": "2023-01-01", "fixed": "2023-01-10"}], "severity": 5}'
    ```
    *(Note: The API contract for POST /advisories is not explicit for creation, this is a simulated endpoint for testing setup)*

2.  **Amend Advisory:**
    ```bash
    curl -X POST http://localhost:5000/advisories/adv-123/amendments \
         -H "Content-Type: application/json" \
         -H "Idempotency-Key: idempotency-key-amend-1" \
         -d '{"day": 20230105, "ranges": [{"introduced": "2023-01-02", "fixed": "2023-01-15"}], "severity": 4}'
    ```

3.  **Withdraw Advisory:**
    ```bash
    curl -X POST http://localhost:5000/advisories/adv-123/withdrawal \
         -H "Content-Type: application/json" \
         -H "Idempotency-Key: idempotency-key-withdraw-1" \
         -d '{"day": 20230115}'
    ```

4.  **Report Late Exploit:**
    ```bash
    curl -X POST http://localhost:5000/advisories/adv-123/exploited \
         -H "Content-Type: application/json" \
         -d '{"day": 20230112, "since": 20230103}'
    ```

### Exposure and Scan Endpoints

1.  **Get Exposures (no filter):**
    ```bash
    curl http://localhost:5000/exposures
    ```
2.  **Get Summary (no filter):**
    ```bash
    curl http://localhost:5000/summary
    ```
3.  **Test Stage 3 Import:**
    ```bash
    curl -X POST http://localhost:5000/_test/import \
         -H "Content-Type: application/json" \
         -d '{"some_stage3_data": "...", "known": 20230101}'
    ```

### Risk Acceptance Endpoints

1.  **Accept Risk:**
    ```bash
    curl -X POST http://localhost:5000/acceptances \
         -H "Content-Type: application/json" \
         -H "Idempotency-Key: idempotency-key-accept-1" \
         -d '{"deployment_id": "dep-xyz", "advisory_id": "adv-123", "until": 20230201, "day": 20230110}'
    ```

## Cleanup

To stop and remove the container:
```bash
wsl -- Ubuntu -- bash -lc "docker stop exposure-app-stage4-container && docker rm exposure-app-stage4-container"
```
