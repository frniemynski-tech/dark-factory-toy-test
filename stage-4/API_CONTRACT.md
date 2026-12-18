# Stage 4 API Contract: Exposure Application

This document outlines the API endpoints for Stage 4 of the Exposure application, based on `SPEC_STAGE_4.md`.

## Base URL
Assumed base URL for API endpoints: `/api/v1`

## Advisory Management Endpoints

### Amend Advisory
- **POST `/advisories/{advisory_id}/amendments`**
  - **Description:** Amends an existing advisory with new details like day, ranges, or severity.
  - **Request Body:**
    ```json
    {
      "day": "integer",
      "ranges": [
        {"introduced": "string", "fixed": "string"}
      ],
      "severity": "integer"
    }
    ```
  - **Headers:** `Idempotency-Key`: "string"
  - **Responses:**
    - `200 OK`: Advisory amended successfully. Response includes the updated advisory object.
    - `409 Conflict` (e.g., `withdrawn`): Advisory cannot be amended (e.g., already withdrawn).
    - `422 Unprocessable Entity`: Validation failed.

### Withdraw Advisory
- **POST `/advisories/{advisory_id}/withdrawal`**
  - **Description:** Withdraws an existing advisory.
  - **Request Body:**
    ```json
    {
      "day": "integer"
    }
    ```
  - **Headers:** `Idempotency-Key`: "string"
  - **Responses:**
    - `200 OK`: Advisory withdrawn successfully. Response includes the updated advisory object.
    - `409 Conflict` (e.g., `withdrawn`): Advisory cannot be withdrawn (e.g., already withdrawn).

### Report Late Exploit
- **POST `/advisories/{advisory_id}/exploited`**
  - **Description:** Reports that an advisory was exploited from a certain day.
  - **Request Body:**
    ```json
    {
      "day": "integer",
      "since": "integer"
    }
    ```
  - **Responses:**
    - `200 OK`: Exploit reported. Response includes the updated advisory object with `exploited_day`.
    - `409 Conflict` (e.g., `before_publication`): `since` day is before the advisory's publication day.
    - `422 Unprocessable Entity`: Validation failed.

## Exposure and Scan Endpoints

### Get Exposures (with past reading)
- **GET `/exposures`**
  - **Query Parameters:**
    - `known` (integer, optional): The day up to which the state is known.
    - `as_of` (integer, optional): The reference day for historical state.
  - **Description:** Retrieves current exposures, optionally reflecting state as of a past day (`known`, `as_of`).
  - **Responses:**
    - `200 OK`: List of exposures.
    - `422 Unprocessable Entity`: Invalid `known` or `as_of` parameters.

### Get Summary (with past reading)
- **GET `/summary`**
  - **Query Parameters:**
    - `known` (integer, optional): The day up to which the state is known.
    - `as_of` (integer, optional): The reference day for historical state.
  - **Description:** Retrieves a summary of exposures, optionally reflecting state as of a past day (`known`, `as_of`).
  - **Responses:**
    - `200 OK`: Summary object.
    - `422 Unprocessable Entity`: Invalid `known` or `as_of` parameters.

### Late Scans Import Test Endpoint
- **POST `/_test/import`**
  - **Description:** Accepts a document exported by the stage-3 service for testing import compatibility.
  - **Request Body:** (Format matching Stage 3 export)
  - **Responses:**
    - `200 OK`: Import completed successfully.
    - `409 Conflict` (`stale_time`): Scan day is too old relative to the imported data.
    - `422 Unprocessable Entity`: Validation failed (e.g., `known` too old).

## Risk Acceptance Endpoints

### Accept Risk
- **POST `/acceptances`**
  - **Description:** Records an acceptance of risk for a deployment and advisory until a specific day.
  - **Request Body:**
    ```json
    {
      "deployment_id": "string",
      "advisory_id": "string",
      "until": "integer",
      "day": "integer"
    }
    ```
  - **Headers:** `Idempotency-Key`: "string"
  - **Responses:**
    - `201 Created`: Risk acceptance recorded. Response includes the acceptance object.
    - `404 Not Found`: Unknown deployment or advisory.
    - `409 Conflict` (`not_exposed`): The advisory is not currently exposing the deployment.

## Notes
- All times are represented as integers representing days.
- `Idempotency-Key` header is required for state-changing operations.
- Requests are ordered by `day` and then by acceptance order.
