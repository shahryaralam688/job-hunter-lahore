import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agents.category_agent import (  # noqa: E402
    BoundedLRUCache,
    CategoryAgent,
    _clean_queries,
)
from agents.pipeline_manager import PipelineManager  # noqa: E402
from agents.recruiter_agent import (  # noqa: E402
    _prefilter_score,
    classify_job_bucket,
    compute_hybrid_score,
    compute_local_overlap_score,
)
from agents.scout_agent import verify_authenticity  # noqa: E402
import database  # noqa: E402
from models import JobBucket  # noqa: E402


# ---------------------------------------------------------------------------
# 1. ScoutAgent: verify_authenticity()
# ---------------------------------------------------------------------------

def test_verify_authenticity_tier1_high_trust():
    now_iso = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    tier1_job = {
        "title": "Senior Backend Engineer (Python / FastAPI)",
        "company": "GitLab",
        "location": "Remote (EMEA / Pakistan)",
        "work_type": "Remote",
        "url": "https://boards.greenhouse.io/gitlab/jobs/12345",
        "source": "greenhouse",
        "source_tier": 1,
        "posted_at": now_iso,
        "description": (
            "GitLab is hiring a Senior Backend Engineer to build scalable distributed APIs "
            "using Python, FastAPI, PostgreSQL, Docker, and GitHub Actions. 100% remote, "
            "async-first team open to engineers in Pakistan and EMEA. Competitive compensation."
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="OK")

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await verify_authenticity(tier1_job, check_live_url=True, fetch_full_jd=False, http_client=client)

    is_valid, enriched = asyncio.run(_run())
    assert is_valid is True
    assert enriched["source_tier"] == 1
    assert enriched["trust_score"] >= 75
    assert enriched["trust_badge"] == "High"
    assert enriched["authenticity_flags"] == []


@pytest.mark.parametrize(
    "bad_desc",
    [
        "Urgent hiring! Pay a small registration fee of PKR 2000 to confirm your interview slot in Lahore. " * 3,
        "We offer unpaid training for 6 months before salary starts. Apply now for junior software role. " * 3,
        "This is a commission only role with no base salary. Work from home in Lahore, Pakistan. " * 3,
        "Send your CV on WhatsApp only at +92-300-1234567 to apply for this developer position. " * 3,
        "Apply by emailing your resume directly to hr.hiring123@gmail.com for immediate interview. " * 3,
    ],
)
def test_verify_authenticity_drops_scam_and_spam(bad_desc: str):
    job = {
        "title": "Software Developer",
        "company": "QuickHire Agency",
        "location": "Lahore, Pakistan",
        "work_type": "On-site",
        "url": "https://example-board.pk/job/999",
        "source": "jooble",
        "source_tier": 3,
        "posted_at": datetime.now(timezone.utc).isoformat(),
        "description": bad_desc,
    }
    is_valid, enriched = asyncio.run(
        verify_authenticity(job, check_live_url=False, fetch_full_jd=False)
    )
    assert is_valid is False
    assert enriched["trust_badge"] == "Low"
    assert len(enriched["authenticity_flags"]) > 0


def test_verify_authenticity_drops_stale_posting():
    old_date = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    job = {
        "title": "Senior React Engineer",
        "company": "Arbisoft",
        "location": "Lahore, Pakistan",
        "work_type": "Hybrid",
        "url": "https://www.linkedin.com/jobs/view/old-123",
        "source": "linkedin",
        "source_tier": 2,
        "posted_at": old_date,
        "description": "Senior React & TypeScript engineer role in Lahore building SaaS web apps. " * 5,
    }
    is_valid, enriched = asyncio.run(
        verify_authenticity(job, check_live_url=False, fetch_full_jd=False)
    )
    assert is_valid is False
    assert "stale_posting" in enriched["authenticity_flags"]


@pytest.mark.parametrize("status_code", [404, 410])
def test_verify_authenticity_drops_dead_links(status_code: int):
    job = {
        "title": "Next.js Engineer",
        "company": "Devsinc",
        "location": "Lahore, Pakistan",
        "work_type": "On-site",
        "url": f"https://boards.greenhouse.io/devsinc/jobs/dead-{status_code}",
        "source": "greenhouse",
        "source_tier": 1,
        "posted_at": datetime.now(timezone.utc).isoformat(),
        "description": "Build Next.js, React, and TypeScript production apps in Lahore, Pakistan. " * 5,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="Not Found")

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await verify_authenticity(job, check_live_url=True, fetch_full_jd=False, http_client=client)

    is_valid, enriched = asyncio.run(_run())
    assert is_valid is False
    assert f"dead_link_{status_code}" in enriched["authenticity_flags"]


# ---------------------------------------------------------------------------
# 2. RecruiterAgent: Strict Geo Pre-Filter & Deterministic Hybrid Rubric
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "geo_lock_text",
    [
        "US citizens only. Must hold active US work authorization.",
        "Contract role — W2 only, no C2C.",
        "Candidates must have UK right to work without sponsorship.",
        "EU residents only. CET timezone required for daily standups.",
        "Must reside in California or New York.",
    ],
)
def test_recruiter_prefilter_rejects_geo_locked_jobs(geo_lock_text: str):
    cv = "Senior Software Engineer in Lahore, Pakistan with Swift, React, Next.js, TypeScript, Python."
    job = {
        "title": "Senior React & TypeScript Engineer",
        "company": "LockedCorp",
        "location": "Remote",
        "description": f"We use React, TypeScript, Next.js. {geo_lock_text}",
    }
    assert _prefilter_score(job, cv, ["React", "TypeScript"]) == -1.0


def test_recruiter_prefilter_keeps_and_boosts_lahore_and_global_remote():
    cv = "Senior Software Engineer in Lahore, Pakistan with Swift, React, Next.js, TypeScript, Python."
    lahore_job = {
        "title": "Full-Stack Next.js & TypeScript Developer",
        "company": "Arbisoft",
        "location": "Lahore, Pakistan",
        "description": "Hybrid in Lahore, Pakistan. React, Next.js, TypeScript, FastAPI.",
        "trust_score": 85,
    }
    global_remote_job = {
        "title": "Senior Frontend Engineer (React / TypeScript)",
        "company": "RemoteFlow",
        "location": "Global Remote (Worldwide / EMEA)",
        "description": "Async-first Global Remote team. React, TypeScript, Next.js.",
        "trust_score": 80,
    }
    assert _prefilter_score(lahore_job, cv, ["React", "Next.js", "TypeScript"]) > 5.0
    assert _prefilter_score(global_remote_job, cv, ["React", "Next.js", "TypeScript"]) > 5.0


def test_recruiter_hybrid_score_deterministic_and_penalizes_ineligible():
    cv = "Senior iOS & Next.js Engineer with Swift, SwiftUI, React, TypeScript, Python."
    job = {
        "title": "Senior iOS & React Engineer",
        "description": "Looking for Swift, SwiftUI, React, TypeScript engineer in Lahore, Pakistan.",
    }
    local_sc = compute_local_overlap_score(job, cv, ["Swift", "SwiftUI", "React", "TypeScript"])
    good_score = compute_hybrid_score(
        local_score=local_sc,
        must_have_matched=["Swift", "SwiftUI", "React", "TypeScript"],
        must_have_missing=[],
        experience_gap_years=0.0,
        pakistan_eligible="true",
        red_flags=[],
    )
    bad_geo_score = compute_hybrid_score(
        local_score=local_sc,
        must_have_matched=["Swift", "SwiftUI", "React", "TypeScript"],
        must_have_missing=[],
        experience_gap_years=0.0,
        pakistan_eligible="false",
        red_flags=["region_locked"],
    )
    assert 70.0 <= good_score <= 100.0
    assert bad_geo_score <= 35.0
    assert good_score > bad_geo_score


def test_recruiter_three_bucket_classification():
    core_job = {
        "title": "Senior iOS Engineer (SwiftUI)",
        "company": "Arbisoft",
        "description": "Build SwiftUI apps in Lahore.",
    }
    adjacent_job = {
        "title": "Mobile Tech Lead (Flutter / iOS)",
        "company": "Systems Limited",
        "description": "Cross-platform mobile leadership with Flutter & Swift.",
    }
    broad_gov_job = {
        "title": "Assistant Director IT (PPSC / PITB)",
        "company": "Punjab Information Technology Board",
        "description": "Government public sector IT role via PPSC in Lahore.",
    }
    broad_mto_job = {
        "title": "Management Trainee Officer (Bank MTO)",
        "company": "HBL",
        "description": "Graduate Trainee / Bank MTO program across Pakistan.",
    }

    assert classify_job_bucket(core_job, 86.0) == JobBucket.CORE_MATCH
    assert classify_job_bucket(adjacent_job, 64.0) == JobBucket.ADJACENT_FIT
    assert classify_job_bucket(broad_gov_job, 82.0) == JobBucket.BROAD_ELIGIBLE
    assert classify_job_bucket(broad_mto_job, 60.0) == JobBucket.BROAD_ELIGIBLE


# ---------------------------------------------------------------------------
# 3. CategoryAgent: avoid_roles, seniority lock & bounded LRU cache
# ---------------------------------------------------------------------------

def test_category_clean_queries_blocks_avoid_roles_and_seniority():
    raw = [
        "Senior iOS Developer",
        "Java Spring Boot Developer",
        "SAP ABAP Consultant",
        "Software Engineering Intern",
        "Next.js TypeScript Developer",
    ]
    cleaned_senior = _clean_queries(
        raw,
        avoid_roles=["Java / Spring Boot", "SAP / ABAP ERP"],
        seniority_level="Senior (4+ years)",
    )
    assert "Senior iOS Developer" in cleaned_senior
    assert "Next.js TypeScript Developer" in cleaned_senior
    assert all("java" not in q.lower() for q in cleaned_senior)
    assert all("sap" not in q.lower() for q in cleaned_senior)
    assert all("intern" not in q.lower() for q in cleaned_senior)

    cleaned_junior = _clean_queries(
        ["Junior React Developer", "Principal Engineer", "Director of Engineering"],
        avoid_roles=[],
        seniority_level="Junior / Entry-Level",
    )
    assert cleaned_junior == ["Junior React Developer"]


def test_category_bounded_lru_cache_eviction():
    cache = BoundedLRUCache(maxsize=64)
    for i in range(80):
        cache.set(f"k{i}", [{"category": f"Cat {i}", "queries": ["Python Dev"]}])
    assert len(cache) == 64
    assert "k0" not in cache
    assert "k15" not in cache
    assert "k16" in cache
    assert "k79" in cache


def test_category_agent_narrows_to_focused_categories():
    async def _noop_log(*_args):
        return None

    async def _noop_state(*_args):
        return None

    agent = CategoryAgent(_noop_log, _noop_state, lambda: False)
    cv_analysis = {
        "seniority_level": "Senior (5+ years)",
        "core_skills": ["Swift", "React", "Next.js", "Python"],
        "avoid_roles": ["Java / Spring Boot", "PHP / Laravel"],
        "search_keywords": ["iOS Developer", "Next.js Developer", "Java Developer", "Trainee Engineer"],
        "job_possibilities": [
            {"role_title": "Senior iOS Engineer", "fit_strength": "Primary", "rationale": "Swift", "search_keywords": ["iOS Developer", "Swift Engineer"]},
            {"role_title": "Full-Stack Next.js Engineer", "fit_strength": "Primary", "rationale": "React", "search_keywords": ["Next.js Developer", "React Developer"]},
        ],
    }
    res = asyncio.run(
        agent.run({"cv_text": "Senior Swift & Next.js engineer", "keywords": ["Swift", "React"], "prompts": {}}, mock_mode=True, cv_analysis=cv_analysis)
    )
    assert 4 <= len(res["categories"]) <= 6
    assert all("java" not in q.lower() for q in res["queries"])
    assert all("trainee" not in q.lower() for q in res["queries"])


# ---------------------------------------------------------------------------
# 4. Database Migration & End-to-End MOCK Pipeline
# ---------------------------------------------------------------------------

def test_db_migration_and_mock_pipeline_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    test_db = tmp_path / "legacy_test.db"
    # Create a legacy jobs table missing category, job_bucket & authenticity columns
    conn = sqlite3.connect(test_db)
    conn.execute(
        """
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            location TEXT NOT NULL,
            work_type TEXT NOT NULL DEFAULT 'On-site',
            url TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL DEFAULT 'linkedin',
            description TEXT NOT NULL DEFAULT '',
            posted_at TEXT,
            match_score REAL NOT NULL DEFAULT 0,
            fit_reason TEXT NOT NULL DEFAULT '',
            missing_skills TEXT NOT NULL DEFAULT '[]',
            salary_or_type TEXT NOT NULL DEFAULT '',
            cv_bullets TEXT NOT NULL DEFAULT '[]',
            cold_pitch TEXT NOT NULL DEFAULT '',
            interview_questions TEXT NOT NULL DEFAULT '[]',
            shortlisted INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'New',
            run_id INTEGER,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(database, "DATABASE_PATH", str(test_db))
    database.init_db()

    # Verify new columns migrated cleanly
    with database.get_conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
    assert {"category", "job_bucket", "trust_score", "trust_badge", "authenticity_flags", "source_tier"}.issubset(cols)

    # Run full 6-agent pipeline in MOCK mode end-to-end
    async def _run_pipeline():
        pm = PipelineManager()
        res = await pm.start_pipeline(mock_mode_override=True)
        assert res["started"] is True
        assert pm._task is not None
        await pm._task

    asyncio.run(_run_pipeline())

    jobs = database.list_jobs(shortlisted_only=False)
    shortlisted = database.list_jobs(shortlisted_only=True)
    runs = database.list_runs(limit=5)
    urls, tcs = database.get_existing_dedup_sets()

    assert len(runs) == 1
    assert runs[0]["status"] == "COMPLETED"
    assert runs[0]["error_message"] is None
    assert len(jobs) > 0
    assert len(shortlisted) > 0
    assert len(urls) == len(jobs)
    assert len(tcs) > 0
    for j in shortlisted:
        assert j["category"] != ""
        assert j["job_bucket"] in ("core_match", "adjacent_fit", "broad_eligible")
        assert j["trust_badge"] in ("High", "Medium", "Low")
        assert 0 <= j["trust_score"] <= 100
        assert j["match_score"] >= 70.0
        assert len(j["cv_bullets"]) == 3
        assert len(j["interview_questions"]) == 2
