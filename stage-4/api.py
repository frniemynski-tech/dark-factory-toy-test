
from flask import Flask, request, jsonify
from pydantic import ValidationError
from typing import List, Dict, Any

from models import (
    AdvisoryAmendment, AdvisoryWithdrawal, LateExploitReport, RiskAcceptance,
    ExposureQuery, Advisory, Exposure, Summary, RiskAcceptanceRecord
)

app = Flask(__name__)

# In-memory storage for demonstration purposes. Replace with a database in production.
advisories: Dict[str, Advisory] = {}
exposures: Dict[str, Dict[str, Exposure]] = {} # deployment_id -> advisory_id -> Exposure
risk_acceptances: Dict[str, RiskAcceptanceRecord] = {}

# Helper to generate unique IDs
def generate_id(prefix: str) -> str:
    import uuid
    return f"{prefix}-{uuid.uuid4()}"

@app.route('/health', methods=['GET'])
def health_check():
    return jsonify({"status": "healthy"}), 200

# Advisory Management Endpoints

@app.route('/advisories', methods=['POST'])
def create_advisory():
    # This endpoint is not in the contract but might be needed for setup or testing
    data = request.json
    try:
        advisory_data = Advisory(**data, id=generate_id("advisory"))
        advisories[advisory_data.id] = advisory_data
        return jsonify(advisory_data.dict()), 201
    except ValidationError as e:
        return jsonify({"error": str(e)}), 422

@app.route('/advisories/<string:advisory_id>/amendments', methods=['POST'])
def amend_advisory(advisory_id: str):
    if advisory_id not in advisories:
        return jsonify({"error": "Advisory not found"}), 404
    
    advisory = advisories[advisory_id]
    if advisory.withdrawn:
        return jsonify({"error": "Advisory is withdrawn and cannot be amended"}), 409

    try:
        amendment_data = AdvisoryAmendment(**request.json)
        
        # Basic validation: ensure amendment day is not before publication day (implied)
        # In a real system, this would be more robust.
        if amendment_data.day < advisory.day:
             return jsonify({"error": "Amendment day cannot be before advisory publication day"}), 422

        advisory.day = amendment_data.day
        advisory.ranges = amendment_data.ranges
        advisory.severity = amendment_data.severity
        
        # Update exposures if any related to this advisory
        # This is a simplified logic; real logic might involve recalculating exposure
        if advisory_id in exposures:
            for exp_id in exposures[advisory_id]:
                # Potentially recalculate exposure details based on new advisory info
                pass # Placeholder for exposure recalculation

        return jsonify(advisory.dict()), 200

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500


@app.route('/advisories/<string:advisory_id>/withdrawal', methods=['POST'])
def withdraw_advisory(advisory_id: str):
    if advisory_id not in advisories:
        return jsonify({"error": "Advisory not found"}), 404

    advisory = advisories[advisory_id]
    if advisory.withdrawn:
        return jsonify({"error": "Advisory is already withdrawn"}), 409

    try:
        withdrawal_data = AdvisoryWithdrawal(**request.json)
        
        # Basic validation: ensure withdrawal day is not before publication day
        if withdrawal_data.day < advisory.day:
            return jsonify({"error": "Withdrawal day cannot be before advisory publication day"}), 422

        advisory.withdrawn = True
        advisory.day = withdrawal_data.day # Update day to withdrawal day? Contract implies it.

        # Mark associated exposures as no longer relevant or update their state
        if advisory_id in exposures:
            for exp_id in exposures[advisory_id]:
                # Potentially update exposure state
                pass # Placeholder for exposure update

        return jsonify(advisory.dict()), 200

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500

@app.route('/advisories/<string:advisory_id>/exploited', methods=['POST'])
def report_late_exploit(advisory_id: str):
    if advisory_id not in advisories:
        return jsonify({"error": "Advisory not found"}), 404

    advisory = advisories[advisory_id]
    
    try:
        exploit_data = LateExploitReport(**request.json)
        
        if exploit_data.day < advisory.day:
            return jsonify({"error": "Exploit day cannot be before advisory publication day"}), 409
        
        if advisory.withdrawn:
            # It's possible an exploited advisory was later withdrawn. The contract doesn't explicitly forbid this.
            # For now, we allow reporting exploits even if withdrawn, but it might be a conflict depending on business rules.
            pass # Or return 409 if this is a conflict

        advisory.exploited_day = exploit_data.day
        # The 'since' parameter in the contract implies the exploit started from 'since' day.
        # The API response only requires updating exploited_day.

        return jsonify(advisory.dict()), 200

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500

# Exposure and Scan Endpoints

@app.route('/exposures', methods=['GET'])
def get_exposures():
    try:
        query_params = ExposureQuery(**request.args)
        # Logic to retrieve exposures based on known and as_of parameters
        # This requires a data store that supports time-travel queries or state snapshots.
        # For this example, we'll return a mock list.
        
        # Placeholder for actual data retrieval logic
        # In a real scenario, you'd query a database with 'known' and 'as_of' filters.
        # For now, return a static list if no filters, or empty if filters are applied without data.
        
        if query_params.known is not None or query_params.as_of is not None:
            # Simulate filtering - return empty or a simplified mock if filters are present
            return jsonify({"message": "Filtering by known/as_of not fully implemented in this mock, returning empty list."}), 200 # Or 422 if filters are invalid without data support
            
        # Return all current exposures if no filters
        all_exposures_list = []
        for deploy_id, advisory_map in exposures.items():
            for adv_id, exp_data in advisory_map.items():
                all_exposures_list.append(exp_data.dict())

        return jsonify(all_exposures_list), 200

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500

@app.route('/summary', methods=['GET'])
def get_summary():
    try:
        query_params = ExposureQuery(**request.args)
        # Logic to retrieve summary based on known and as_of parameters
        # Placeholder for actual data retrieval logic
        
        if query_params.known is not None or query_params.as_of is not None:
            return jsonify({"message": "Filtering by known/as_of not fully implemented in this mock, returning empty summary."}), 200

        # Calculate summary from current exposures
        summary_data = Summary(total_exposures=len(exposures)) # Simplified count
        return jsonify(summary_data.dict()), 200

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500

@app.route('/_test/import', methods=['POST'])
def import_stage3_data():
    # This endpoint is for testing import compatibility from Stage 3.
    # The actual implementation would parse the provided Stage 3 export format
    # and ingest it into the current system's data structures.
    # For this mock, we'll just acknowledge the request and perform basic validation.
    try:
        data = request.json # Assume this is the Stage 3 export data
        
        # Placeholder validation checks based on API contract:
        # - Check for 'known' parameter if it exists in the payload, ensure it's not too old.
        # - Perform other validation as per Stage 3 export format and Stage 4 rules.

        known_day = data.get("known") # Assuming 'known' might be in the payload
        if known_day is not None and not isinstance(known_day, int):
            return jsonify({"error": "Invalid type for 'known' parameter"}), 422
            
        # Simulate 'stale_time' conflict if known_day is too old relative to system's 'current' day (mocked)
        # Example: If system's 'current_day' is 100, and known_day is 50, it might be stale.
        # This requires a concept of 'current_day' which is not defined here.
        # For now, we'll just return success or basic validation errors.

        return jsonify({"message": "Stage 3 data import simulation successful"}), 200

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500

# Risk Acceptance Endpoints

@app.route('/acceptances', methods=['POST'])
def accept_risk():
    try:
        acceptance_data = RiskAcceptance(**request.json)
        
        # Validate if deployment_id and advisory_id exist and if the advisory is exposing the deployment
        if acceptance_data.deployment_id not in exposures: # simplified check
             # In a real system, you'd check if deployment exists and if it's currently exposed by the advisory_id
             return jsonify({"error": f"Deployment {acceptance_data.deployment_id} not found or not exposed by advisory {acceptance_data.advisory_id}"}), 404

        # Check if the advisory is actually exposing the deployment at the given 'day'
        # This is a complex check, simplified here:
        advisory_exposes_deployment = False
        if acceptance_data.advisory_id in advisories:
            advisory = advisories[acceptance_data.advisory_id]
            # Check if advisory is active and relevant to the deployment on 'acceptance_data.day'
            # For simplicity, assume if advisory exists and is not withdrawn before 'day', it might expose it.
            # A real check would involve looking at advisory ranges, severity, and deployment details.
            if not advisory.withdrawn and acceptance_data.day >= advisory.day:
                # More sophisticated check required here
                advisory_exposes_deployment = True # Placeholder
        
        if not advisory_exposes_deployment:
            return jsonify({"error": f"Advisory {acceptance_data.advisory_id} is not currently exposing deployment {acceptance_data.deployment_id}"}), 409

        # Check idempotency key
        idempotency_key = request.headers.get('Idempotency-Key')
        if not idempotency_key:
            return jsonify({"error": "Idempotency-Key header is required"}), 400

        # Store acceptance
        record_id = generate_id("acceptance")
        new_acceptance = RiskAcceptanceRecord(
            id=record_id,
            deployment_id=acceptance_data.deployment_id,
            advisory_id=acceptance_data.advisory_id,
            until=acceptance_data.until,
            day=acceptance_data.day
        )
        risk_acceptances[record_id] = new_acceptance
        
        # In a real system, this would also affect exposure calculations
        
        return jsonify(new_acceptance.dict()), 201

    except ValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500

if __name__ == '__main__':
    # For development: run with debug=True. For production, use a proper WSGI server.
    # The Dockerfile will handle running this.
    app.run(debug=True, host='0.0.0.0', port=5000)
