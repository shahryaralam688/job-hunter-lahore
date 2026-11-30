import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re
from typing import Any, Dict, List, Optional, Set, Tuple
import xml.etree.ElementTree as ET

import httpx
from bs4 import BeautifulSoup

from agents.base import BaseAgent
from config import (
    ADZUNA_APP_ID,
    ADZUNA_APP_KEY,
    GOOGLE_SHEET_WEBHOOK_URL,
    GREENHOUSE_BOARDS,
    JOOBLE_API_KEY,
    LEVER_BOARDS,
    RAPIDAPI_KEY,
)
from database import get_existing_dedup_sets
from mock_data import get_mock_jobs
from models import AgentStatus

SOURCE_TIER_MAP: Dict[str, int] = {
    # Tier 1: Direct Company ATS
    "greenhouse": 1,
    "lever": 1,
    # Tier 2: Major Job Boards & Curated Tech Boards
    "linkedin": 2,
    "indeed": 2,
    "glassdoor": 2,
    "google": 2,
    "himalayas": 2,
    "weworkremotely": 2,
    "remoteok": 2,
    "remotive": 2,
    "arbeitnow": 2,
    "mock": 2,
    # Tier 3: Aggregators & Local Scraped Feeds
    "jooble": 3,
    "jobz.pk": 3,
    "adzuna": 3,
    "jsearch": 3,
}

_HARD_SCAM_PHRASES = (
    "registration fee",
    "processing fee",
    "security deposit",
    "pay to apply",
    "unpaid training",
    "commission only",
    "commission-only",
    "earn daily",
    "send money",
)

_WHATSAPP_PATTERNS = ("whatsapp", "wa.me/", "chat.whatsapp.com")
_PERSONAL_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+-]+@(?:gmail|yahoo|ymail|hotmail|outlook|live|aol|rediffmail)\.com\b",
    re.IGNORECASE,
)
_CORPORATE_APPLY_HINTS = (
    "greenhouse.io",
    "lever.co",
    "workday",
    "ashbyhq.com",
    "bamboohr",
    "careers.",
    "apply on",
    "linkedin.com/jobs",
    "indeed.com",
)
_GENERIC_COMPANIES = {
    "",
    "confidential",
    "confidential company",
    "undisclosed",
    "unknown",
    "unknown company",
    "employer",
    "n/a",
    "none",
    "pakistan employer (jobz.pk)",
}


def get_source_tier(source: str) -> int:
    return SOURCE_TIER_MAP.get((source or "").strip().lower(), 3)


def _parse_posted_at(raw_value: Any) -> Optional[datetime]:
    if not raw_value:
        return None
    if isinstance(raw_value, (int, float)):
        ts = float(raw_value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None

    text = str(raw_value).strip()
    if not text or text.lower() in ("nan", "none", "null"):
        return None

    # Numeric epoch string
    if text.isdigit():
        ts = float(text)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None

    # ISO-8601
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass

    # RFC-2822 (RSS pubDate)
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass

    # YYYY-MM-DD fallback
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return None


def _compute_trust_badge(score: int) -> str:
    if score >= 75:
        return "High"
    if score >= 45:
        return "Medium"
    return "Low"


async def verify_authenticity(
    job: Dict[str, Any],
    *,
    check_live_url: bool = True,
    fetch_full_jd: bool = True,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """
    Validate a job posting for freshness, live URL, scam/spam signals, and JD completeness.
    Returns (is_valid, enriched_job_with_trust_metadata).
    """
    enriched = dict(job)
    source = str(enriched.get("source") or "").lower()
    source_tier = int(enriched.get("source_tier") or get_source_tier(source))
    enriched["source_tier"] = source_tier

    flags: List[str] = []
    drop_reasons: List[str] = []

    title = str(enriched.get("title") or "").strip()
    company = str(enriched.get("company") or "").strip()
    description = str(enriched.get("description") or "").strip()
    url = str(enriched.get("url") or "").strip()
    combined = f"{title} {description}".lower()

    # 1. Freshness check
    age_days: Optional[float] = None
    posted_dt = _parse_posted_at(enriched.get("posted_at"))
    if posted_dt is not None:
        now = datetime.now(timezone.utc)
        age_days = max(0.0, (now - posted_dt).total_seconds() / 86400.0)
        if age_days > 21.0:
            flags.append("stale_posting")
            drop_reasons.append("stale_posting")
        elif age_days > 14.0:
            flags.append("stale_posting")

    # 2. Scam & Spam Detector
    for phrase in _HARD_SCAM_PHRASES:
        if phrase in combined:
            flag_name = f"scam_phrase:{phrase.replace(' ', '_')}"
            flags.append(flag_name)
            drop_reasons.append(flag_name)

    has_corporate_apply = source_tier == 1 or any(h in url.lower() for h in _CORPORATE_APPLY_HINTS)

    # WhatsApp-only application detection
    if any(wp in combined for wp in _WHATSAPP_PATTERNS):
        if "whatsapp only" in combined or "apply via whatsapp" in combined or "send cv on whatsapp" in combined or not has_corporate_apply:
            flags.append("whatsapp_only_apply")
            drop_reasons.append("whatsapp_only_apply")

    # Personal email-only application detection
    if _PERSONAL_EMAIL_RE.search(description):
        if not has_corporate_apply or "send cv to" in combined or "email your cv" in combined or "apply at" in combined:
            flags.append("personal_email_apply")
            drop_reasons.append("personal_email_apply")

    # Missing or Confidential company check
    company_lower = company.lower()
    missing_company = company_lower in _GENERIC_COMPANIES or "confidential" in company_lower
    if missing_company:
        flags.append("confidential_or_missing_company")
        if source_tier == 3 and not has_corporate_apply:
            drop_reasons.append("confidential_or_missing_company")

    # If already disqualified on scam/stale checks, skip network I/O
    if drop_reasons:
        enriched["trust_score"] = 10
        enriched["trust_badge"] = "Low"
        enriched["authenticity_flags"] = flags
        return False, enriched

    # 3 & 4. Live URL Check + Full JD Snapshot (for real non-mock URLs)
    url_verified = source == "mock"
    own_client = False
    client = http_client

    if (check_live_url or (fetch_full_jd and len(description) < 250)) and url.startswith("http") and source != "mock":
        if client is None:
            client = httpx.AsyncClient(
                timeout=6.0,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (compatible; JobHunterLahore/2.0)"},
            )
            own_client = True

        try:
            need_body = fetch_full_jd and len(description) < 250
            resp: Optional[httpx.Response] = None

            if not need_body and check_live_url:
                resp = await client.head(url)
                if resp.status_code in (403, 405, 501):
                    resp = await client.get(url)
            elif need_body:
                resp = await client.get(url)

            if resp is not None:
                if resp.status_code in (404, 410):
                    flags.append(f"dead_link_{resp.status_code}")
                    enriched["trust_score"] = 0
                    enriched["trust_badge"] = "Low"
                    enriched["authenticity_flags"] = flags
                    return False, enriched

                if 200 <= resp.status_code < 400:
                    url_verified = True
                    if need_body and resp.text:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
                            tag.decompose()
                        extracted = soup.get_text(" ", strip=True)
                        if len(extracted) > len(description):
                            description = extracted[:6000]
                            enriched["description"] = description
        except Exception:
            # Network hiccup on anti-bot boards shouldn't falsely drop Tier 1/2 jobs, just note unverified
            flags.append("url_check_unverified")
        finally:
            if own_client and client is not None:
                await client.aclose()

    # Re-evaluate description completeness after optional snapshot fetch
    if len(description) < 120:
        flags.append("thin_description")
        enriched["trust_score"] = 25
        enriched["trust_badge"] = "Low"
        enriched["authenticity_flags"] = flags
        return False, enriched

    # 5. Deterministic Trust Score (0-100)
    tier_base = {1: 85, 2: 65, 3: 45}.get(source_tier, 45)
    score = tier_base

    if age_days is not None:
        if age_days <= 7.0:
            score += 10
        elif age_days > 14.0:
            score -= 25
    if url_verified:
        score += 5
    if not missing_company:
        score += 5
    else:
        score -= 20

    # Mild penalty for non-fatal flags (excluding stale_posting already accounted above)
    for flag in flags:
        if flag == "url_check_unverified":
            score -= 5
        elif flag not in ("stale_posting", "confidential_or_missing_company"):
            score -= 15

    score = max(0, min(100, int(score)))
    enriched["trust_score"] = score
    enriched["trust_badge"] = _compute_trust_badge(score)
    enriched["authenticity_flags"] = flags
    return True, enriched


def _infer_work_type(title: str, location: str, description: str, is_remote: bool = False) -> str:
    combined = f"{title} {location} {description}".lower()
    if is_remote or "remote" in combined:
        if "hybrid" in combined:
            return "Hybrid"
        return "Remote"
    if "hybrid" in combined:
        return "Hybrid"
    return "On-site"


def _classify_job_category(job: Dict[str, Any], categories: List[Dict[str, Any]]) -> str:
    text = f"{job.get('title', '')} {job.get('description', '')[:500]}".lower()
    if any(k in text for k in ("bank", "fintech", "credit", "core banking", "payment")):
        return "Banking & FinTech IT Department"
    if any(k in text for k in ("lecturer", "professor", "faculty", "university", "lab engineer")):
        return "University CS Lecturer / Lab Engineer"
    if any(k in text for k in ("pitb", "nadra", "sbp", "assistant director", "govt", "government")):
        return "Government & Public Sector IT"
    if any(k in text for k in ("ios", "swift", "swiftui", "android", "flutter", "react native", "mobile")):
        return "Mobile & iOS Engineering"
    if any(k in text for k in ("ai ", "machine learning", "ml ", "llm", "genai", "data scientist")):
        return "AI / Machine Learning & LLM Agents"
    if any(k in text for k in ("devops", "cloud", "aws", "gcp", "kubernetes", "docker", "sre")):
        return "Cloud, DevOps & SRE"
    if any(k in text for k in ("cyber", "infosec", "security", "soc ")):
        return "Cybersecurity & Bank InfoSec"
    if any(k in text for k in ("qa ", "quality assurance", "selenium", "playwright", "automation test")):
        return "QA Automation & Software Testing"
    if any(k in text for k in ("unity", "ar ", "vr ", "arkit", "game")):
        return "AR/VR, Unity & Spatial Computing"
    if any(k in text for k in ("erp", "sap", "oracle", "database", "dba")):
        return "ERP, SAP, Oracle & Enterprise IT"
    if any(k in text for k in ("project manager", "product manager", "scrum")):
        return "Technical Project / Product Management"
    if job.get("work_type") == "Remote":
        return "Global Remote Software Engineering"
    if categories:
        return str(categories[0].get("category", "Software & Full-Stack Engineering"))
    return "Software & Full-Stack Engineering"


# ---------------------------------------------------------------------------
# Tier 1: Direct Company ATS Fetchers (Greenhouse & Lever)
# ---------------------------------------------------------------------------

async def _fetch_greenhouse(limit_per_board: int = 8) -> List[Dict[str, Any]]:
    if not GREENHOUSE_BOARDS:
        return []
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        async def _one_board(board: str) -> List[Dict[str, Any]]:
            board_jobs: List[Dict[str, Any]] = []
            try:
                resp = await client.get(
                    f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
                    params={"content": "true"},
                )
                if resp.status_code != 200:
                    return []
                for item in resp.json().get("jobs", []):
                    title = str(item.get("title") or "").strip()
                    url = str(item.get("absolute_url") or "").strip()
                    if not title or not url:
                        continue
                    loc = str((item.get("location") or {}).get("name") or "Remote")
                    loc_l = loc.lower()
                    # Prioritize Pakistan, Remote, EMEA, or Worldwide roles
                    if not any(
                        tok in loc_l
                        for tok in ("pakistan", "lahore", "karachi", "islamabad", "remote", "anywhere", "worldwide", "emea", "global")
                    ):
                        continue
                    raw_html = str(item.get("content") or "")
                    desc = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)[:6000]
                    board_jobs.append(
                        {
                            "title": title,
                            "company": board.replace("-", " ").title(),
                            "location": loc,
                            "work_type": _infer_work_type(title, loc, desc, "remote" in loc_l),
                            "url": url,
                            "source": "greenhouse",
                            "source_tier": 1,
                            "description": desc,
                            "posted_at": str(item.get("updated_at") or ""),
                        }
                    )
                    if len(board_jobs) >= limit_per_board:
                        break
            except Exception:
                return []
            return board_jobs

        batches = await asyncio.gather(*(_one_board(b) for b in GREENHOUSE_BOARDS), return_exceptions=True)
        for batch in batches:
            if isinstance(batch, list):
                results.extend(batch)
    return results


async def _fetch_lever(limit_per_board: int = 8) -> List[Dict[str, Any]]:
    if not LEVER_BOARDS:
        return []
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        async def _one_board(company: str) -> List[Dict[str, Any]]:
            board_jobs: List[Dict[str, Any]] = []
            try:
                resp = await client.get(
                    f"https://api.lever.co/v0/postings/{company}",
                    params={"mode": "json"},
                )
                if resp.status_code != 200:
                    return []
                data = resp.json()
                if not isinstance(data, list):
                    return []
                for item in data:
                    title = str(item.get("text") or "").strip()
                    url = str(item.get("hostedUrl") or item.get("applyUrl") or "").strip()
                    if not title or not url:
                        continue
                    cats = item.get("categories") or {}
                    loc = str(cats.get("location") or "Remote")
                    workplace = str(item.get("workplaceType") or "")
                    loc_l = f"{loc} {workplace}".lower()
                    if not any(
                        tok in loc_l
                        for tok in ("pakistan", "lahore", "karachi", "islamabad", "remote", "anywhere", "worldwide", "emea", "global")
                    ):
                        continue
                    desc = str(item.get("descriptionPlain") or "")
                    if not desc and item.get("description"):
                        desc = BeautifulSoup(str(item["description"]), "html.parser").get_text(" ", strip=True)
                    board_jobs.append(
                        {
                            "title": title,
                            "company": company.replace("-", " ").title(),
                            "location": loc,
                            "work_type": _infer_work_type(title, loc, desc, "remote" in loc_l),
                            "url": url,
                            "source": "lever",
                            "source_tier": 1,
                            "description": desc[:6000],
                            "posted_at": str(item.get("createdAt") or ""),
                        }
                    )
                    if len(board_jobs) >= limit_per_board:
                        break
            except Exception:
                return []
            return board_jobs

        batches = await asyncio.gather(*(_one_board(c) for c in LEVER_BOARDS), return_exceptions=True)
        for batch in batches:
            if isinstance(batch, list):
                results.extend(batch)
    return results


# ---------------------------------------------------------------------------
# Tier 2 & Tier 3: Job Boards & Aggregator APIs
# ---------------------------------------------------------------------------

async def _fetch_remoteok(limit: int = 12) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get(
            "https://remoteok.com/api",
            headers={"User-Agent": "JobHunterLahore/2.0"},
        )
        resp.raise_for_status()
        data = resp.json()
        for item in data[1:]:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or item.get("apply_url") or "").strip()
            title = str(item.get("position") or "").strip()
            if not url or not title:
                continue
            results.append(
                {
                    "title": title,
                    "company": str(item.get("company") or "Remote Company"),
                    "location": str(item.get("location") or "Global Remote"),
                    "work_type": "Remote",
                    "url": url,
                    "source": "remoteok",
                    "source_tier": 2,
                    "description": BeautifulSoup(str(item.get("description") or ""), "html.parser").get_text(" ", strip=True)[:6000],
                    "posted_at": str(item.get("date") or ""),
                }
            )
            if len(results) >= limit:
                break
    return results


async def _fetch_remotive(limit: int = 12) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get("https://remotive.com/api/remote-jobs?category=software-dev&limit=20")
        resp.raise_for_status()
        jobs = resp.json().get("jobs", [])
        for item in jobs:
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            if not url or not title:
                continue
            results.append(
                {
                    "title": title,
                    "company": str(item.get("company_name") or "Remote Company"),
                    "location": str(item.get("candidate_required_location") or "Worldwide Remote"),
                    "work_type": "Remote",
                    "url": url,
                    "source": "remotive",
                    "source_tier": 2,
                    "description": BeautifulSoup(str(item.get("description") or ""), "html.parser").get_text(" ", strip=True)[:6000],
                    "posted_at": str(item.get("publication_date") or ""),
                }
            )
            if len(results) >= limit:
                break
    return results


async def _fetch_weworkremotely(limit: int = 10) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get("https://weworkremotely.com/categories/remote-programming-jobs.rss")
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
            url = (item.findtext("link") or "").strip()
            desc = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ", strip=True)
            if not url or not title:
                continue
            company = title.split(":", 1)[0].strip() if ":" in title else "WeWorkRemotely"
            clean_title = title.split(":", 1)[1].strip() if ":" in title else title
            results.append(
                {
                    "title": clean_title,
                    "company": company,
                    "location": "Remote",
                    "work_type": "Remote",
                    "url": url,
                    "source": "weworkremotely",
                    "source_tier": 2,
                    "description": desc[:6000],
                    "posted_at": (item.findtext("pubDate") or "").strip(),
                }
            )
            if len(results) >= limit:
                break
    return results


async def _fetch_arbeitnow(limit: int = 15) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get("https://www.arbeitnow.com/api/job-board-api")
        resp.raise_for_status()
        for item in resp.json().get("data", []):
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            if not url or not title:
                continue
            is_remote = bool(item.get("remote", False))
            loc = str(item.get("location") or ("Remote" if is_remote else "Global"))
            desc = BeautifulSoup(str(item.get("description") or ""), "html.parser").get_text(" ", strip=True)
            results.append(
                {
                    "title": title,
                    "company": str(item.get("company_name") or "Tech Company"),
                    "location": loc,
                    "work_type": "Remote" if is_remote else _infer_work_type(title, loc, desc, False),
                    "url": url,
                    "source": "arbeitnow",
                    "source_tier": 2,
                    "description": desc[:6000],
                    "posted_at": str(item.get("created_at") or ""),
                }
            )
            if len(results) >= limit:
                break
    return results


async def _fetch_himalayas(limit: int = 15) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get("https://himalayas.app/jobs/api?limit=25")
        resp.raise_for_status()
        for item in resp.json().get("jobs", []):
            url = str(item.get("applicationLink") or item.get("guid") or "").strip()
            title = str(item.get("title") or "").strip()
            if not url or not title:
                continue
            desc = BeautifulSoup(str(item.get("description") or item.get("excerpt") or ""), "html.parser").get_text(" ", strip=True)
            results.append(
                {
                    "title": title,
                    "company": str(item.get("companyName") or "Remote Company"),
                    "location": ", ".join(item.get("locationRestrictions") or []) or "Worldwide Remote",
                    "work_type": "Remote",
                    "url": url,
                    "source": "himalayas",
                    "source_tier": 2,
                    "description": desc[:6000],
                    "posted_at": str(item.get("pubDate") or ""),
                }
            )
            if len(results) >= limit:
                break
    return results


async def _fetch_jooble(limit: int = 25) -> List[Dict[str, Any]]:
    if not JOOBLE_API_KEY:
        return []
    results: List[Dict[str, Any]] = []
    queries = [
        {"keywords": "Software Engineer", "location": "Pakistan"},
        {"keywords": "IT Officer Developer", "location": "Pakistan"},
        {"keywords": "Remote Software Developer", "location": ""},
    ]
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for q in queries:
            try:
                resp = await client.post(
                    f"https://jooble.org/api/{JOOBLE_API_KEY}",
                    json=q,
                    headers={"Content-Type": "application/json"},
                )
                if resp.status_code != 200:
                    continue
                for item in resp.json().get("jobs", []):
                    url = str(item.get("link") or "").strip()
                    title = str(item.get("title") or "").strip()
                    if not url or not title:
                        continue
                    loc = str(item.get("location") or q["location"] or "Remote")
                    snippet = BeautifulSoup(str(item.get("snippet") or ""), "html.parser").get_text(" ", strip=True)
                    results.append(
                        {
                            "title": title,
                            "company": str(item.get("company") or "Jooble Employer"),
                            "location": loc,
                            "work_type": _infer_work_type(title, loc, snippet, "remote" in loc.lower()),
                            "url": url,
                            "source": "jooble",
                            "source_tier": 3,
                            "description": snippet[:6000],
                            "posted_at": str(item.get("updated") or ""),
                        }
                    )
                    if len(results) >= limit:
                        return results
            except Exception:
                continue
    return results


async def _fetch_adzuna(limit: int = 15) -> List[Dict[str, Any]]:
    if not (ADZUNA_APP_ID and ADZUNA_APP_KEY):
        return []
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get(
            "https://api.adzuna.com/v1/api/jobs/gb/search/1",
            params={
                "app_id": ADZUNA_APP_ID,
                "app_key": ADZUNA_APP_KEY,
                "what": "remote software engineer",
                "results_per_page": limit,
            },
        )
        resp.raise_for_status()
        for item in resp.json().get("results", []):
            url = str(item.get("redirect_url") or "").strip()
            title = str(item.get("title") or "").strip()
            if not url or not title:
                continue
            results.append(
                {
                    "title": title,
                    "company": str((item.get("company") or {}).get("display_name") or "Adzuna Employer"),
                    "location": str((item.get("location") or {}).get("display_name") or "Remote"),
                    "work_type": "Remote",
                    "url": url,
                    "source": "adzuna",
                    "source_tier": 3,
                    "description": str(item.get("description") or "")[:6000],
                    "posted_at": str(item.get("created") or ""),
                }
            )
    return results


async def _fetch_jsearch(limit: int = 15) -> List[Dict[str, Any]]:
    if not RAPIDAPI_KEY:
        return []
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(
            "https://jsearch.p.rapidapi.com/search",
            params={"query": "Software Engineer in Pakistan", "num_pages": "1"},
            headers={
                "X-RapidAPI-Key": RAPIDAPI_KEY,
                "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
            },
        )
        resp.raise_for_status()
        for item in resp.json().get("data", [])[:limit]:
            url = str(item.get("job_apply_link") or item.get("job_google_link") or "").strip()
            title = str(item.get("job_title") or "").strip()
            if not url or not title:
                continue
            loc = ", ".join(filter(None, [item.get("job_city"), item.get("job_country")])) or "Pakistan"
            results.append(
                {
                    "title": title,
                    "company": str(item.get("employer_name") or "Employer"),
                    "location": loc,
                    "work_type": "Remote" if item.get("job_is_remote") else "On-site",
                    "url": url,
                    "source": "jsearch",
                    "source_tier": 3,
                    "description": str(item.get("job_description") or "")[:6000],
                    "posted_at": str(item.get("job_posted_at_datetime_utc") or ""),
                }
            )
    return results


async def _fetch_jobz_pk(limit: int = 12) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    urls = [
        "https://www.jobz.pk/it-software-jobs/",
        "https://www.jobz.pk/jobs-in-lahore/",
    ]
    async with httpx.AsyncClient(
        timeout=12.0,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
    ) as client:
        for page_url in urls:
            try:
                resp = await client.get(page_url)
                if resp.status_code != 200:
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                for a in soup.select("a[href]"):
                    href = str(a.get("href") or "").strip()
                    text = a.get_text(" ", strip=True)
                    if (
                        "jobz.pk" in href
                        and href.endswith(".html")
                        and len(text) > 12
                        and not any(r["url"] == href for r in results)
                    ):
                        results.append(
                            {
                                "title": text[:160],
                                "company": "Pakistan Employer (Jobz.pk)",
                                "location": "Pakistan",
                                "work_type": "On-site",
                                "url": href,
                                "source": "jobz.pk",
                                "source_tier": 3,
                                "description": f"{text} — Listed on Jobz.pk Pakistan.",
                                "posted_at": "",
                            }
                        )
                    if len(results) >= limit:
                        break
            except Exception:
                continue
    return results


class ScoutAgent(BaseAgent):
    name = "scout"
    label = "Scout Agent"

    async def run(
        self,
        settings: Dict[str, Any],
        mock_mode: bool,
        category_queries: List[str] | None = None,
        categories: List[Dict[str, Any]] | None = None,
        cv_analysis: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        self.start_timer()
        self.check_cancelled()

        keywords: List[str] = settings.get("keywords", [])
        cv_keywords: List[str] = list((cv_analysis or {}).get("search_keywords", []))
        cv_brief: str = str((cv_analysis or {}).get("search_context_brief", "")).strip()
        location: str = settings.get("location", "Lahore, Pakistan")
        hours_old: int = int(settings.get("hours_old", 72))

        if cv_brief:
            await self.log(f"Using CV Search Context: {cv_brief}")

        await self.set_state(
            AgentStatus.RUNNING,
            f"Harvesting {'mock feed' if mock_mode else 'Tier-1 ATS, boards & APIs in parallel'}",
            0,
            len(category_queries or cv_keywords or keywords),
        )

        raw_jobs: List[Dict[str, Any]] = []

        if mock_mode:
            await self.log("Mock/Test Mode active — loading simulated Pakistan & Remote job feed.")
            await asyncio.sleep(0.35)
            self.check_cancelled()
            raw_jobs = get_mock_jobs()
            for j in raw_jobs:
                j.setdefault("source_tier", 2)
            await self.set_state(
                AgentStatus.RUNNING,
                f"Deduplicating & verifying {len(raw_jobs)} mock postings",
                len(raw_jobs),
                len(raw_jobs),
            )
        else:
            from jobspy import scrape_jobs

            merged_queries: List[str] = []
            seen_q: Set[str] = set()
            for q in list(category_queries or []) + cv_keywords:
                clean_q = " ".join(str(q).strip().split())
                if clean_q and clean_q.lower() not in seen_q:
                    seen_q.add(clean_q.lower())
                    merged_queries.append(clean_q)

            if merged_queries:
                query_groups = merged_queries[:14]
                search_targets = [
                    {"location": "Pakistan", "is_remote": False, "label": "Pakistan"},
                    {"location": "Pakistan", "is_remote": True, "label": "Remote"},
                ]
            else:
                query_groups = [
                    " OR ".join(keywords[:3]) if keywords else "Software Engineer",
                    " OR ".join(keywords[3:]) if len(keywords) > 3 else "TypeScript React",
                ]
                search_targets = [
                    {"location": location, "is_remote": False, "label": location},
                    {"location": "Pakistan", "is_remote": True, "label": "Remote"},
                ]

            feed_fetchers = [
                ("Greenhouse ATS (Tier 1)", _fetch_greenhouse),
                ("Lever ATS (Tier 1)", _fetch_lever),
                ("Himalayas API (Tier 2)", _fetch_himalayas),
                ("RemoteOK API (Tier 2)", _fetch_remoteok),
                ("Remotive API (Tier 2)", _fetch_remotive),
                ("WeWorkRemotely RSS (Tier 2)", _fetch_weworkremotely),
                ("Arbeitnow API (Tier 2)", _fetch_arbeitnow),
                ("Jooble API (Tier 3)", _fetch_jooble),
                ("Jobz.pk Pakistan (Tier 3)", _fetch_jobz_pk),
            ]
            if ADZUNA_APP_ID and ADZUNA_APP_KEY:
                feed_fetchers.append(("Adzuna API (Tier 3)", _fetch_adzuna))
            if RAPIDAPI_KEY:
                feed_fetchers.append(("JSearch RapidAPI (Tier 3)", _fetch_jsearch))

            total_steps = len(query_groups) * len(search_targets) + 1
            step = 1

            # Layer 1: Concurrent parallel fetch of all Tier 1 ATS & Tier 2/3 feeds
            await self.set_state(
                AgentStatus.RUNNING,
                f"Fetching {len(feed_fetchers)} ATS & API feeds in parallel...",
                step,
                total_steps,
            )
            feed_results = await asyncio.gather(
                *(fetcher() for _, fetcher in feed_fetchers),
                return_exceptions=True,
            )
            for (feed_name, _), res in zip(feed_fetchers, feed_results):
                if isinstance(res, Exception):
                    await self.log(f"{feed_name} fetch warning: {res}", level="WARN")
                elif isinstance(res, list) and res:
                    raw_jobs.extend(res)
                    await self.log(f"Fetched {len(res)} postings from {feed_name}.")

            # Layer 2: jobspy (LinkedIn, Indeed, Google Jobs, Glassdoor — Tier 2)
            for target in search_targets:
                for term in query_groups:
                    self.check_cancelled()
                    step += 1
                    await self.set_state(
                        AgentStatus.RUNNING,
                        f"Deep scraping '{term}' ({target['label']})",
                        step,
                        total_steps,
                    )
                    await self.log(
                        f"Deep scraping LinkedIn, Indeed, Google & Glassdoor: '{term}' in {target['label']} (last {hours_old}h)"
                    )
                    try:
                        df = await asyncio.to_thread(
                            scrape_jobs,
                            site_name=["linkedin", "indeed", "google", "glassdoor"],
                            search_term=term,
                            location=target["location"],
                            results_wanted=10,
                            hours_old=hours_old,
                            country_indeed="Pakistan",
                            is_remote=target["is_remote"],
                            linkedin_fetch_description=True,
                        )
                        if df is not None and not df.empty:
                            for _, row in df.iterrows():
                                job_url = str(row.get("job_url") or "").strip()
                                if not job_url or job_url == "nan":
                                    continue
                                title = str(row.get("title") or "Untitled Role")
                                company = str(row.get("company") or "Unknown Company")
                                loc = str(row.get("location") or target["label"])
                                desc = str(row.get("description") or "")
                                if desc == "nan":
                                    desc = ""
                                site = str(row.get("site") or "linkedin").lower()
                                raw_jobs.append(
                                    {
                                        "title": title,
                                        "company": company,
                                        "location": loc,
                                        "work_type": _infer_work_type(title, loc, desc, target["is_remote"]),
                                        "url": job_url,
                                        "source": site,
                                        "source_tier": get_source_tier(site),
                                        "description": desc[:6000],
                                        "posted_at": str(row.get("date_posted") or ""),
                                    }
                                )
                            await self.log(f"Found {len(df)} postings for '{term}' ({target['label']}).")
                        else:
                            await self.log(f"No postings returned for '{term}' ({target['label']}).")
                    except Exception as exc:
                        await self.log(
                            f"Scraper warning for '{term}' ({target['label']}): {exc}",
                            level="WARN",
                        )

        # O(1) in-memory deduplication loaded once from SQLite
        existing_urls, existing_tc = get_existing_dedup_sets()
        seen_urls: Set[str] = set(existing_urls)
        seen_tc: Set[Tuple[str, str]] = set(existing_tc)
        deduped_jobs: List[Dict[str, Any]] = []
        duplicates = 0

        for job in raw_jobs:
            self.check_cancelled()
            url = job["url"]
            tc_key = (
                " ".join(job.get("title", "").lower().split()),
                " ".join(job.get("company", "").lower().split()),
            )
            is_generic_co = tc_key[1] in _GENERIC_COMPANIES
            if url in seen_urls or (not is_generic_co and tc_key in seen_tc):
                duplicates += 1
                continue
            seen_urls.add(url)
            if not is_generic_co:
                seen_tc.add(tc_key)
            job["category"] = _classify_job_category(job, categories or [])
            job["source_tier"] = int(job.get("source_tier") or get_source_tier(job.get("source", "")))
            deduped_jobs.append(job)

        # Authenticity & Ghost-Job Verification (concurrent with bounded semaphore)
        sem = asyncio.Semaphore(8)
        verified_jobs: List[Dict[str, Any]] = []
        rejected_authenticity = 0

        async with httpx.AsyncClient(
            timeout=6.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; JobHunterLahore/2.0)"},
        ) as verify_client:
            async def _check_one(job_item: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
                async with sem:
                    return await verify_authenticity(
                        job_item,
                        check_live_url=not mock_mode,
                        fetch_full_jd=not mock_mode,
                        http_client=verify_client,
                    )

            auth_results = await asyncio.gather(*(_check_one(j) for j in deduped_jobs))
            for is_valid, enriched_job in auth_results:
                if is_valid:
                    verified_jobs.append(enriched_job)
                else:
                    rejected_authenticity += 1

        # Prioritize higher trust & Tier 1 direct ATS postings first
        verified_jobs.sort(key=lambda j: (j.get("trust_score", 0), -j.get("source_tier", 3)), reverse=True)

        # Sync verified new jobs to Google Sheet webhook if configured
        if GOOGLE_SHEET_WEBHOOK_URL and verified_jobs and not mock_mode:
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    await client.post(
                        GOOGLE_SHEET_WEBHOOK_URL,
                        json={"type": "raw_jobs", "jobs": verified_jobs},
                    )
                await self.log(f"Listed {len(verified_jobs)} verified IT jobs in Google Sheet master list.")
            except Exception as exc:
                await self.log(f"Google Sheet raw-jobs sync skipped ({exc})", level="WARN")

        # Pass top 30 verified new jobs forward to Recruiter/Writer pipeline
        batch_for_pipeline = verified_jobs[:30]

        await self.log(
            f"Scout complete: {len(raw_jobs)} scraped, {duplicates} duplicates skipped, "
            f"{rejected_authenticity} scam/stale/dead dropped, {len(verified_jobs)} verified -> "
            f"passing top {len(batch_for_pipeline)} to Recruiter."
        )
        await self.set_state(
            AgentStatus.COMPLETED,
            f"{len(verified_jobs)} verified ({rejected_authenticity} filtered, {duplicates} dupes)",
            len(batch_for_pipeline),
            len(raw_jobs),
        )

        return {
            "total_scraped": len(raw_jobs),
            "duplicates_skipped": duplicates,
            "rejected_authenticity": rejected_authenticity,
            "total_new_found": len(verified_jobs),
            "jobs": batch_for_pipeline,
        }
