from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field


class AgentStatus(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ERROR = "ERROR"


class JobStatus(str, Enum):
    NEW = "New"
    APPLIED = "Applied"
    INTERVIEW = "Interview"
    REJECTED = "Rejected"


class TrustBadge(str, Enum):
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class JobBucket(str, Enum):
    CORE_MATCH = "core_match"
    ADJACENT_FIT = "adjacent_fit"
    BROAD_ELIGIBLE = "broad_eligible"


class RecruiterEvaluation(BaseModel):
    match_score: float = Field(..., ge=0, le=100, description="Deterministic hybrid match score from 0 to 100")
    fit_reason: str = Field(..., description="One-line explanation of candidate fit")
    missing_skills: List[str] = Field(default_factory=list, description="Key skills missing from CV")
    salary_or_type: str = Field(..., description="Work type and salary if mentioned, e.g. 'Hybrid · Lahore · PKR 300k'")
    job_bucket: JobBucket = Field(default=JobBucket.CORE_MATCH, description="core_match, adjacent_fit, or broad_eligible")
    must_have_matched: List[str] = Field(default_factory=list, description="Must-have skills matched from CV")
    must_have_missing: List[str] = Field(default_factory=list, description="Must-have skills missing from CV")
    experience_gap_years: float = Field(default=0.0, description="Years gap between required and candidate experience")
    pakistan_eligible: str = Field(default="unclear", description="true, false, or unclear")
    red_flags: List[str] = Field(default_factory=list, description="Risk or mismatch flags")


class WriterKit(BaseModel):
    cv_bullets: List[str] = Field(..., min_length=3, max_length=3, description="3 tailored ATS-friendly CV bullets")
    cold_pitch: str = Field(..., description="3-line direct cold pitch for hiring manager")
    interview_questions: List[str] = Field(..., min_length=2, max_length=2, description="2 likely technical interview questions")


class JobRecord(BaseModel):
    id: Optional[int] = None
    title: str
    company: str
    location: str
    work_type: str = "On-site"
    url: str
    source: str = "linkedin"
    category: str = ""
    job_bucket: JobBucket = JobBucket.CORE_MATCH
    description: str = ""
    posted_at: Optional[str] = None
    match_score: float = 0.0
    fit_reason: str = ""
    missing_skills: List[str] = Field(default_factory=list)
    salary_or_type: str = ""
    cv_bullets: List[str] = Field(default_factory=list)
    cold_pitch: str = ""
    interview_questions: List[str] = Field(default_factory=list)
    shortlisted: bool = False
    status: JobStatus = JobStatus.NEW
    trust_score: int = 50
    trust_badge: TrustBadge = TrustBadge.MEDIUM
    authenticity_flags: List[str] = Field(default_factory=list)
    source_tier: int = 2
    run_id: Optional[int] = None
    created_at: Optional[str] = None


class JobStatusUpdate(BaseModel):
    status: JobStatus


class SettingsPayload(BaseModel):
    cv_text: str
    keywords: List[str]
    location: str
    hours_old: int = Field(ge=1, le=720)
    min_match_score: float = Field(ge=0, le=100)
    telegram_enabled: bool = False
    auto_schedule_enabled: bool = False
    mock_mode: bool = True
    prompts: dict[str, str]


class AgentStateSnapshot(BaseModel):
    name: str
    label: str
    status: AgentStatus = AgentStatus.IDLE
    current_task: str = "Waiting for pipeline run"
    items_processed: int = 0
    items_total: int = 0
    execution_time_ms: int = 0


class PipelineRunRequest(BaseModel):
    mock_mode: Optional[bool] = None


class JobPossibility(BaseModel):
    role_title: str = Field(..., description="Viable job title/direction based on the CV")
    fit_strength: str = Field(..., description="Primary, Secondary, or Adjacent")
    rationale: str = Field(..., description="Why this CV qualifies for this possibility")
    search_keywords: List[str] = Field(default_factory=list, description="2-3 concise portal search queries")


class CVAnalysisResult(BaseModel):
    candidate_summary: str
    seniority_level: str
    core_skills: List[str] = Field(default_factory=list)
    domains: List[str] = Field(default_factory=list)
    job_possibilities: List[JobPossibility] = Field(default_factory=list)
    search_keywords: List[str] = Field(default_factory=list)
    avoid_roles: List[str] = Field(default_factory=list)
    search_context_brief: str


class CVAnalyzeRequest(BaseModel):
    cv_text: Optional[str] = None
    keywords: Optional[List[str]] = None
    mock_mode: Optional[bool] = None
