
from pydantic import BaseModel, Field
from typing import List, Optional

class AdvisoryAmendment(BaseModel):
    day: int
    ranges: List[dict] = Field(default_factory=list)
    severity: int

class AdvisoryWithdrawal(BaseModel):
    day: int

class LateExploitReport(BaseModel):
    day: int
    since: int

class RiskAcceptance(BaseModel):
    deployment_id: str
    advisory_id: str
    until: int
    day: int

class ExposureQuery(BaseModel):
    known: Optional[int] = None
    as_of: Optional[int] = None

class Stage3ImportRequest(BaseModel):
    # Assuming a structure matching Stage 3 export
    pass

class Advisory(BaseModel):
    id: str
    day: int
    ranges: List[dict] = []
    severity: int
    withdrawn: bool = False
    exploited_day: Optional[int] = None

class Exposure(BaseModel):
    id: str # deployment_id
    advisory_id: str
    # ... other exposure details ...

class Summary(BaseModel):
    total_exposures: int = 0
    # ... other summary details ...

class RiskAcceptanceRecord(BaseModel):
    id: str
    deployment_id: str
    advisory_id: str
    until: int
    day: int
