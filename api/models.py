# api/models.py
# The shapes of the data the API sends and receives, as Pydantic models.
# They mirror web/lib/types.ts exactly, so the frontend and the backend agree.
# FastAPI uses them to CHECK incoming requests (bad data gets a clear error, never reaches the engine)
# and to describe every endpoint on the /docs page.

from typing import Literal

from pydantic import BaseModel, Field

Status = Literal["verified", "review", "flagged"]
Origin = Literal["this paper", "cited"]
Stage = Literal["ingest", "filter", "extract", "verify", "assemble"]
RunStatus = Literal["queued", "running", "done", "failed"]


class Row(BaseModel):
    """One extracted value: one row of the results table (same fields as Row in types.ts)."""

    id: str
    status: Status
    material: str
    property: str
    property_std: str
    value: str
    error: str
    unit: str
    value_std: float | None
    error_std: float | None
    unit_std: str
    conditions: str
    origin: Origin
    reference: str
    paper: str
    page: int
    evidence: str
    checks: list[str]
    provider: str


class RunStats(BaseModel):
    """Where a finished run's time and tokens went (the efficiency report)."""

    seconds: float  # wall-clock time of the whole run
    papers: int
    pages_total: int
    pages_sent: int  # pages that mentioned the properties and were sent to the AI
    papers_from_cache: int  # papers read before: no AI calls needed
    ai_calls: int  # answers used
    failed_calls: int  # calls that errored (rate limited, busy, bad key...)
    rate_limited: int  # how many of those were 429s
    hedges: int  # backups started because a call was slow
    tokens_in: int
    tokens_out: int
    waited_seconds: float  # total time calls waited for room in a rate-limit budget
    calls_by_engine: dict[str, int]
    engines_off: dict[str, str]  # engines switched off, and why (e.g. a rejected key)


class Run(BaseModel):
    """One extraction run. The frontend asks for this every second to move the pipeline bar."""

    id: str
    status: RunStatus
    stage: Stage | None
    detail: str
    rows: list[Row] = []
    failures: list[str] = []  # parts of papers that couldn't be read, in plain English
    stats: RunStats | None = None  # filled in when the run is done


class Paper(BaseModel):
    """An uploaded paper. Its id is a fingerprint of the file's content, so the same PDF = the same id."""

    id: str
    name: str
    size: int
    pages: int


class RunRequest(BaseModel):
    paper_ids: list[str] = Field(min_length=1, max_length=20)
    properties: str = Field(default="", max_length=500)  # empty = extract every property the papers report


class SuggestRequest(BaseModel):
    paper_ids: list[str] = Field(min_length=1, max_length=20)


class Suggestion(BaseModel):
    name: str
    unit: str
    papers: list[str]


class SuggestResponse(BaseModel):
    items: list[Suggestion]
    failures: list[str]


class Health(BaseModel):
    status: Literal["ok"]
    engines: list[str]  # which AI engines have keys set (names only, never the keys)
