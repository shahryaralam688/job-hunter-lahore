import asyncio
from collections import Counter
import math
import re
from typing import Any, Dict, List, Literal

from pydantic import BaseModel, Field

from agents.base import BaseAgent
from agents.llm_helper import generate_with_fallback
from config import DEFAULT_SYSTEM_PROMPTS, GEMINI_API_KEY
from models import AgentStatus, JobBucket, RecruiterEvaluation


class BatchEvaluationItem(BaseModel):
    index: int
    must_have_matched: List[str] = Field(default_factory=list)
    must_have_missing: List[str] = Field(default_factory=list)
    experience_gap_years: float = Field(default=0.0, ge=-5, le=20)
    pakistan_eligible: Literal["true", "false", "unclear"] = "unclear"
    red_flags: List[str] = Field(default_factory=list)
    fit_reason: str = ""
    salary_or_type: str = ""


class BatchEvaluationResponse(BaseModel):
    evaluations: List[BatchEvaluationItem]


EXCLUDE_TITLE_TERMS = (
    "plumbing", "plumber", "draughtsman", "hvac", "mechanical", "civil engineer",
    "electrical engineer", "driver", "chef", "cook", "nurse", "pharmacist",
    "housekeeping", "security guard", "receptionist", "call center",
    "principal ", "distinguished ", "vp of engineering", "chief technology",
)

INELIGIBLE_REGION_TERMS = (
    "us citizens only",
    "us citizen only",
    "u.s. citizens",
    "us work authorization",
    "w2 only",
    "w-2 only",
    "uk right to work",
    "right to work in the uk",
    "eu residents only",
    "eu citizenship",
    "eu work permit",
    "must reside in the us",
    "must reside in",
    "cet timezone required",
    "united states only",
    "us only",
    "uk only",
    "canada only",
    "germany only",
    "security clearance",
    "10+ years",
    "12+ years",
    "15+ years",
)

PAKISTAN_FRIENDLY_BOOST_TERMS = (
    "lahore",
    "pakistan",
    "global remote",
    "worldwide",
    "emea",
    "async",
    "anywhere",
    "karachi",
    "islamabad",
)

RELEVANT_TERMS = (
    "software", "developer", "engineer", "react", "next", "typescript", "javascript",
    "ios", "swift", "mobile", "python", "fastapi", "node", "ai", "ml", "data",
    "full stack", "fullstack", "frontend", "backend", "cloud", "devops", "qa",
    "unity", "ar", "vr", "it officer", "banking", "fintech", "lecturer", "faculty",
    "computer science", "cyber", "erp", "product manager", "tech",
)

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "your", "will", "have",
    "are", "our", "you", "job", "role", "team", "work", "years", "experience",
    "using", "strong", "skills", "building", "looking", "join", "must", "plus",
}


def _tokenize(text: str) -> List[str]:
    tokens = re.findall(r"[a-zA-Z0-9+#.-]{2,}", text.lower())
    return [t.strip(".-") for t in tokens if len(t.strip(".-")) >= 2 and t not in _STOPWORDS]


def compute_local_overlap_score(
    job: Dict[str, Any],
    cv_text: str,
    cv_skills: List[str] | None = None,
) -> float:
    """
    Compute a deterministic 0-100 local relevance score combining TF-IDF-style token
    cosine similarity and direct skill keyword overlap.
    """
    job_text = f"{job.get('title', '')} {job.get('title', '')} {job.get('description', '')}"
    job_tokens = _tokenize(job_text)
    cv_tokens = _tokenize(cv_text)
    if not job_tokens or not cv_tokens:
        return 0.0

    job_counts = Counter(job_tokens)
    cv_counts = Counter(cv_tokens)

    # Sublinear TF cosine similarity
    shared = set(job_counts) & set(cv_counts)
    dot = sum((1.0 + math.log(job_counts[t])) * (1.0 + math.log(cv_counts[t])) for t in shared)
    norm_j = math.sqrt(sum((1.0 + math.log(c)) ** 2 for c in job_counts.values()))
    norm_c = math.sqrt(sum((1.0 + math.log(c)) ** 2 for c in cv_counts.values()))
    cosine = (dot / (norm_j * norm_c)) if (norm_j and norm_c) else 0.0
    tfidf_score = min(100.0, cosine * 180.0)

    # Direct skill overlap score
    default_skills = [
        "swift", "swiftui", "uikit", "ios", "react", "next.js", "nextjs",
        "typescript", "tailwind", "unity", "arkit", "arfoundation", "c#",
        "python", "fastapi", "node.js", "postgresql", "docker", "graphql",
    ]
    skill_pool = list({s.lower() for s in (cv_skills or []) if len(s.strip()) >= 2} | set(default_skills))
    cv_lower = cv_text.lower()
    job_lower = job_text.lower()

    cv_present = [s for s in skill_pool if s in cv_lower]
    matched_skills = [s for s in cv_present if s in job_lower]
    skill_ratio = len(matched_skills) / max(1, min(6, len(cv_present)))
    skill_score = min(100.0, skill_ratio * 100.0)

    return round(min(100.0, 0.45 * tfidf_score + 0.55 * skill_score), 1)


def compute_hybrid_score(
    local_score: float,
    must_have_matched: List[str],
    must_have_missing: List[str],
    experience_gap_years: float,
    pakistan_eligible: str,
    red_flags: List[str],
) -> float:
    """
    Deterministically compute final 0-100 match_score:
      30% local keyword/TF-IDF overlap + 70% structured LLM rubric score,
      with hard penalties for non-Pakistan eligibility and red flags.
    """
    matched_n = len(must_have_matched)
    missing_n = len(must_have_missing)
    total_must = matched_n + missing_n
    if total_must > 0:
        rubric_base = (matched_n / total_must) * 100.0
    else:
        rubric_base = local_score

    # Experience gap penalty (only when candidate lacks required years)
    exp_penalty = min(25.0, max(0.0, float(experience_gap_years)) * 6.0)
    rubric_score = max(0.0, rubric_base - exp_penalty)

    elig = (pakistan_eligible or "unclear").strip().lower()
    if elig == "true":
        rubric_score = min(100.0, rubric_score + 5.0)

    combined = 0.30 * max(0.0, min(100.0, local_score)) + 0.70 * rubric_score

    # Hard penalties
    if elig == "false":
        combined = min(35.0, max(0.0, combined - 45.0))
    if red_flags:
        combined -= min(35.0, len(red_flags) * 10.0)

    return round(max(0.0, min(100.0, combined)), 1)


BROAD_ELIGIBLE_TERMS = (
    "ppsc",
    "fpsc",
    "pitb",
    "nadra",
    "sbp",
    "government",
    "public sector",
    "assistant director",
    "bank mto",
    "management trainee",
    "mto ",
    "graduate trainee",
    "trainee officer",
    "it officer",
)


def classify_job_bucket(job: Dict[str, Any], match_score: float) -> JobBucket:
    """
    Classify each evaluated role into one of 3 buckets:
      - broad_eligible: Government / PPSC / PITB / Bank MTO / Graduate Trainee roles
      - core_match: High CV/stack match (match_score >= 75)
      - adjacent_fit: Transferable skills / similar roles (55 <= match_score < 75, or fallback)
    """
    text = f"{job.get('title', '')} {job.get('company', '')} {job.get('category', '')} {job.get('description', '')[:600]}".lower()
    if any(term in text for term in BROAD_ELIGIBLE_TERMS):
        return JobBucket.BROAD_ELIGIBLE
    if match_score >= 75.0:
        return JobBucket.CORE_MATCH
    return JobBucket.ADJACENT_FIT


def _prefilter_score(
    job: Dict[str, Any],
    cv_text: str,
    cv_skills: List[str] | None = None,
) -> float:
    title = job.get("title", "").lower()
    desc = job.get("description", "").lower()
    loc = job.get("location", "").lower()
    combined = f"{title} {loc} {desc[:2000]}"

    if any(bad in title for bad in EXCLUDE_TITLE_TERMS):
        return -1.0
    if any(region in combined for region in INELIGIBLE_REGION_TERMS):
        return -1.0

    hits = sum(1 for kw in RELEVANT_TERMS if kw in combined)
    cv_words = {w.strip(".,-()/").lower() for w in cv_text.split() if len(w) > 3}
    dynamic_skills = {s.lower() for s in (cv_skills or []) if len(s.strip()) > 1}
    target_tokens = dynamic_skills | {"swift", "swiftui", "react", "next", "typescript", "python", "fastapi", "unity", "docker"}
    cv_hits = sum(1 for w in target_tokens if w in combined and (w in cv_words or w in dynamic_skills))
    pk_boost_hits = sum(1 for p in PAKISTAN_FRIENDLY_BOOST_TERMS if p in combined)
    pk_bonus = min(6.0, pk_boost_hits * 2.5)
    trust_bonus = float(job.get("trust_score", 50)) / 50.0
    return hits + cv_hits * 2.0 + pk_bonus + trust_bonus


def _local_fallback_evaluate(
    job: Dict[str, Any],
    cv_text: str,
    cv_skills: List[str] | None = None,
) -> RecruiterEvaluation:
    text = f"{job['title']} {job['description']}".lower()
    loc_text = f"{job.get('location', '')} {job.get('description', '')}".lower()
    cv_lower = cv_text.lower()

    target_skills = list(
        {s.lower() for s in (cv_skills or []) if len(s.strip()) >= 2}
        | {
            "swift", "swiftui", "uikit", "ios", "react", "next.js", "nextjs",
            "typescript", "tailwind", "unity", "arkit", "arfoundation", "c#",
            "python", "fastapi", "node.js", "docker", "postgresql",
        }
    )
    matched = [s for s in target_skills if s in text and s in cv_lower]

    pakistan_eligible = (
        "false"
        if any(region in loc_text for region in INELIGIBLE_REGION_TERMS)
        else (
            "true"
            if any(tok in loc_text for tok in PAKISTAN_FRIENDLY_BOOST_TERMS)
            else "unclear"
        )
    )

    if "java" in text and "spring boot" in text:
        missing = ["Java", "Spring Boot", "Apache Kafka", "Kubernetes"]
        local_sc = compute_local_overlap_score(job, cv_text, cv_skills)
        final_score = compute_hybrid_score(
            local_score=local_sc,
            must_have_matched=[],
            must_have_missing=missing,
            experience_gap_years=2.0,
            pakistan_eligible=pakistan_eligible,
            red_flags=["core_stack_mismatch"],
        )
        return RecruiterEvaluation(
            match_score=final_score,
            fit_reason="Core stack requires Java/Spring Boot & Kafka, outside your iOS/React/Python profile.",
            missing_skills=missing,
            job_bucket=classify_job_bucket(job, final_score),
            must_have_matched=[],
            must_have_missing=missing,
            experience_gap_years=2.0,
            pakistan_eligible=pakistan_eligible,
            red_flags=["core_stack_mismatch"],
            salary_or_type=f"{job.get('work_type', 'On-site')} · {job.get('location', 'Pakistan')}",
        )

    missing = []
    if "postgresql" in text and "postgresql" not in cv_lower:
        missing.append("PostgreSQL")
    if "react native" in text and "react native" not in cv_lower:
        missing.append("React Native")
    if "kubernetes" in text and "kubernetes" not in cv_lower:
        missing.append("Kubernetes")

    local_sc = compute_local_overlap_score(job, cv_text, cv_skills)
    must_matched = matched[:5] if matched else ["Software Engineering"]
    final_score = compute_hybrid_score(
        local_score=local_sc,
        must_have_matched=must_matched,
        must_have_missing=missing,
        experience_gap_years=0.0,
        pakistan_eligible=pakistan_eligible,
        red_flags=[],
    )

    salary_or_type = f"{job.get('work_type', 'On-site')} · {job.get('location', 'Pakistan')}"
    if "pkr" in text:
        salary_or_type += " · PKR listed"
    elif "$2,400" in text:
        salary_or_type += " · $2,400–$3,200/mo"

    return RecruiterEvaluation(
        match_score=final_score,
        fit_reason=f"Overlap on {', '.join(must_matched[:4])} for {job.get('work_type', 'On-site')} role at {job['company']}.",
        missing_skills=missing,
        job_bucket=classify_job_bucket(job, final_score),
        must_have_matched=must_matched,
        must_have_missing=missing,
        experience_gap_years=0.0,
        pakistan_eligible=pakistan_eligible,
        red_flags=[],
        salary_or_type=salary_or_type,
    )


class RecruiterAgent(BaseAgent):
    name = "recruiter"
    label = "Recruiter Agent"

    async def run(
        self,
        jobs: List[Dict[str, Any]],
        settings: Dict[str, Any],
        mock_mode: bool,
        cv_analysis: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        self.start_timer()
        self.check_cancelled()

        if not jobs:
            await self.log("No new jobs to evaluate.")
            await self.set_state(AgentStatus.COMPLETED, "No new jobs to screen", 0, 0)
            return {"evaluated": [], "shortlisted": []}

        cv_text = settings.get("cv_text", "")
        raw_min_score = float(settings.get("min_match_score", 7.0))
        # Backward-compatible threshold: convert 0-10 scale (e.g., 7.0) to 0-100 scale (70.0)
        min_score_100 = raw_min_score * 10.0 if raw_min_score <= 10.0 else raw_min_score

        system_prompt = settings.get("prompts", {}).get("recruiter") or DEFAULT_SYSTEM_PROMPTS["recruiter"]
        cv_skills: List[str] = list((cv_analysis or {}).get("core_skills", []))
        cv_context: str = str((cv_analysis or {}).get("search_context_brief", "")).strip()

        if not mock_mode and (not GEMINI_API_KEY or GEMINI_API_KEY == "your_gemini_api_key_here"):
            raise RuntimeError("GEMINI_API_KEY is missing. Set it or enable Mock/Test Mode.")

        # Step 1: Strict Geo-Eligibility & Relevance Pre-Filter
        scored_candidates = []
        skipped_prefilter = 0
        for job in jobs:
            rel = _prefilter_score(job, cv_text, cv_skills)
            if rel < 0:
                skipped_prefilter += 1
                continue
            scored_candidates.append((rel, job))

        scored_candidates.sort(key=lambda x: x[0], reverse=True)
        filtered_jobs = [j for _, j in scored_candidates[:30]]

        if skipped_prefilter or len(jobs) > len(filtered_jobs):
            await self.log(
                f"Pre-filtered {len(jobs)} jobs -> keeping top {len(filtered_jobs)} Pakistan-eligible roles "
                f"({skipped_prefilter} geo-locked or unrelated dropped)."
            )

        evaluated: List[Dict[str, Any]] = []
        shortlisted: List[Dict[str, Any]] = []
        total = len(filtered_jobs)
        batch_size = 5  # Tighter 5-job batches with temperature=0.0 for zero scoring drift

        for start in range(0, total, batch_size):
            self.check_cancelled()
            batch = filtered_jobs[start : start + batch_size]
            await self.set_state(
                AgentStatus.RUNNING,
                f"Rubric scoring jobs {start + 1}-{start + len(batch)} of {total}",
                start,
                total,
            )

            eval_map: Dict[int, RecruiterEvaluation] = {}

            if mock_mode:
                await asyncio.sleep(0.25)
                for idx, job in enumerate(batch):
                    eval_map[idx] = _local_fallback_evaluate(job, cv_text, cv_skills)
            else:
                jobs_block = "\n\n".join(
                    f"[JOB {idx}]\nTitle: {j['title']}\nCompany: {j['company']}\n"
                    f"Location: {j['location']} ({j.get('work_type', 'On-site')})\n"
                    f"Trust: {j.get('trust_badge', 'Medium')} ({j.get('trust_score', 50)}/100)\n"
                    f"Description: {j.get('description', '')[:1100]}"
                    for idx, j in enumerate(batch)
                )
                prompt = (
                    f"CV SEARCH CONTEXT BRIEF:\n{cv_context or 'Not provided'}\n\n"
                    f"CANDIDATE CV:\n{cv_text[:2500]}\n\n"
                    f"EVALUATE THESE {len(batch)} JOBS USING THE STRICT RUBRIC:\n{jobs_block}\n\n"
                    "Return JSON with 'evaluations': list of objects with:\n"
                    "- 'index' (0-based int)\n"
                    "- 'must_have_matched' (list of must-have skills clearly present in CV)\n"
                    "- 'must_have_missing' (list of must-have skills missing from CV)\n"
                    "- 'experience_gap_years' (float: required_years - candidate_years, 0 if met/exceeded)\n"
                    "- 'pakistan_eligible' ('true' if Lahore/Pakistan/Global/EMEA remote, 'false' if US/EU/UK-only, else 'unclear')\n"
                    "- 'red_flags' (list of risk flags such as stack mismatch, vague JD, agency spam)\n"
                    "- 'fit_reason' (1 concise line)\n"
                    "- 'salary_or_type' (string)"
                )
                try:
                    raw_text = await generate_with_fallback(
                        contents=prompt,
                        system_instruction=system_prompt,
                        response_schema=BatchEvaluationResponse,
                        temperature=0.0,
                        timeout_seconds=20.0,
                    )
                    if raw_text:
                        parsed = BatchEvaluationResponse.model_validate_json(raw_text)
                        for item in parsed.evaluations:
                            if 0 <= item.index < len(batch):
                                job_ref = batch[item.index]
                                local_sc = compute_local_overlap_score(job_ref, cv_text, cv_skills)
                                final_score = compute_hybrid_score(
                                    local_score=local_sc,
                                    must_have_matched=item.must_have_matched,
                                    must_have_missing=item.must_have_missing,
                                    experience_gap_years=item.experience_gap_years,
                                    pakistan_eligible=item.pakistan_eligible,
                                    red_flags=item.red_flags,
                                )
                                eval_map[item.index] = RecruiterEvaluation(
                                    match_score=final_score,
                                    fit_reason=item.fit_reason or "Evaluated via structured rubric.",
                                    missing_skills=item.must_have_missing,
                                    job_bucket=classify_job_bucket(job_ref, final_score),
                                    must_have_matched=item.must_have_matched,
                                    must_have_missing=item.must_have_missing,
                                    experience_gap_years=item.experience_gap_years,
                                    pakistan_eligible=item.pakistan_eligible,
                                    red_flags=item.red_flags,
                                    salary_or_type=item.salary_or_type
                                    or f"{job_ref.get('work_type', 'On-site')} · {job_ref.get('location', 'Pakistan')}",
                                )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self.log(
                        f"Gemini rubric fallback used for jobs {start + 1}-{start + len(batch)} ({exc})",
                        level="WARN",
                    )

            for idx, job in enumerate(batch):
                ev = eval_map.get(idx) or _local_fallback_evaluate(job, cv_text, cv_skills)
                bucket_val = ev.job_bucket.value if isinstance(ev.job_bucket, JobBucket) else str(ev.job_bucket)
                is_shortlisted = ev.match_score >= min_score_100 and ev.pakistan_eligible != "false"
                merged = {
                    **job,
                    "match_score": round(ev.match_score, 1),
                    "fit_reason": ev.fit_reason,
                    "missing_skills": ev.missing_skills,
                    "salary_or_type": ev.salary_or_type,
                    "job_bucket": bucket_val,
                    "shortlisted": is_shortlisted,
                }
                evaluated.append(merged)

                if is_shortlisted:
                    shortlisted.append(merged)
                    await self.log(
                        f"SHORTLISTED [{merged['match_score']:.1f}/100 · {bucket_val} · Trust:{job.get('trust_badge', 'Medium')}] "
                        f"{job['title']} @ {job['company']} — {ev.fit_reason}"
                    )
                else:
                    await self.log(
                        f"SKIPPED [{merged['match_score']:.1f}/100 < {min_score_100:.0f} · {bucket_val}] "
                        f"{job['title']} @ {job['company']}"
                    )

            await self.set_state(
                AgentStatus.RUNNING,
                f"Screened {start + len(batch)}/{total} ({len(shortlisted)} shortlisted)",
                start + len(batch),
                total,
            )

        await self.set_state(
            AgentStatus.COMPLETED,
            f"Shortlisted {len(shortlisted)} of {total} jobs (min {min_score_100:.0f}/100)",
            total,
            total,
        )
        return {"evaluated": evaluated, "shortlisted": shortlisted}
