import asyncio
from collections import OrderedDict
import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional

import httpx

from agents.base import BaseAgent
from agents.llm_helper import generate_with_fallback
from config import GEMINI_API_KEY, GOOGLE_SHEET_WEBHOOK_URL
from models import AgentStatus


class BoundedLRUCache:
    """Thread-safe-enough single-loop bounded LRU cache (max 64 entries)."""

    def __init__(self, maxsize: int = 64) -> None:
        self.maxsize = maxsize
        self._store: OrderedDict[str, List[Dict[str, Any]]] = OrderedDict()

    def get(self, key: str) -> Optional[List[Dict[str, Any]]]:
        if key not in self._store:
            return None
        self._store.move_to_end(key)
        return self._store[key]

    def set(self, key: str, value: List[Dict[str, Any]]) -> None:
        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = value
        while len(self._store) > self.maxsize:
            self._store.popitem(last=False)

    def clear(self) -> None:
        self._store.clear()

    def __contains__(self, key: str) -> bool:
        return key in self._store

    def __len__(self) -> int:
        return len(self._store)


_CATEGORY_CACHE = BoundedLRUCache(maxsize=64)

# Focused 6-category fallback list aligned with Lahore + Global Remote software engineering CVs
DEFAULT_FOCUSED_CATEGORIES: List[Dict[str, Any]] = [
    {
        "category": "1. Mobile & iOS Engineering",
        "why_fit": "Swift, SwiftUI, UIKit, Combine & production iOS apps",
        "queries": ["iOS Developer", "Swift Engineer"],
    },
    {
        "category": "2. Full-Stack & Frontend (React / Next.js)",
        "why_fit": "React, Next.js App Router, TypeScript & Tailwind CSS",
        "queries": ["Next.js Developer", "React TypeScript Developer"],
    },
    {
        "category": "3. AR/VR & Unity Spatial Computing",
        "why_fit": "Unity 3D, ARKit, ARFoundation & C# interactive apps",
        "queries": ["Unity Developer", "AR VR Developer"],
    },
    {
        "category": "4. Backend & Python / Node APIs",
        "why_fit": "Python, FastAPI, Node.js, PostgreSQL & REST/GraphQL",
        "queries": ["Python FastAPI Developer", "Backend Engineer"],
    },
    {
        "category": "5. Software Engineering (Lahore Tech & FinTech)",
        "why_fit": "Core Software Engineering across Lahore product houses & fintech",
        "queries": ["Software Engineer", "Full Stack Developer"],
    },
    {
        "category": "6. Global Remote Engineering (Pakistan Eligible)",
        "why_fit": "EMEA / Global remote React, iOS & Full-Stack roles",
        "queries": ["Remote Software Engineer", "Remote TypeScript Developer"],
    },
]

# Backward-compatible alias
DEFAULT_ENGINEER_CATEGORIES = DEFAULT_FOCUSED_CATEGORIES

_NON_IT_TERMS = (
    "plumbing",
    "hvac",
    "draughtsman",
    "driver",
    "chef",
    "nurse",
    "civil",
    "mechanical",
    "housekeeping",
    "call center",
)

_SENIOR_LOCK_EXCLUDE = ("intern", "internship", "trainee", "fresh graduate", "apprentice", "entry level")
_JUNIOR_MID_LOCK_EXCLUDE = ("principal", "staff", "director", "vp ", "vice president", "chief ", "head of", "architect")


def _seniority_excluded_terms(seniority_level: str) -> tuple[str, ...]:
    s = (seniority_level or "").lower()
    if any(k in s for k in ("senior", "staff", "principal", "lead")):
        return _SENIOR_LOCK_EXCLUDE
    if any(k in s for k in ("junior", "entry", "mid", "intern", "fresh")):
        return _JUNIOR_MID_LOCK_EXCLUDE
    return ()


def _expand_avoid_terms(avoid_roles: Optional[Iterable[str]]) -> List[str]:
    terms: List[str] = list(_NON_IT_TERMS)
    if not avoid_roles:
        return terms
    for item in avoid_roles:
        raw = str(item).strip().lower()
        if not raw:
            continue
        terms.append(raw)
        # Also split slash/comma separated role groups like "Java / Spring Boot"
        for part in re.split(r"[/,|]+", raw):
            token = part.strip()
            if len(token) >= 2 and token not in terms:
                terms.append(token)
    return terms


def _clean_queries(
    raw_queries: List[Any],
    avoid_roles: Optional[Iterable[str]] = None,
    seniority_level: str = "",
) -> List[str]:
    blocked_terms = _expand_avoid_terms(avoid_roles)
    seniority_blocked = _seniority_excluded_terms(seniority_level)

    cleaned: List[str] = []
    for q in raw_queries:
        text = " ".join(str(q).strip().split())
        if not text:
            continue
        lower = text.lower()

        if any(bad in lower for bad in blocked_terms):
            continue
        if any(bad in lower for bad in seniority_blocked):
            continue

        # Keep queries concise (max 4 words) for higher job portal recall
        words = text.split()
        if len(words) > 4:
            text = " ".join(words[:4])

        if text.lower() not in {c.lower() for c in cleaned}:
            cleaned.append(text)
    return cleaned[:3]


def _build_focused_categories_from_cv(
    cv_analysis: Optional[Dict[str, Any]],
    avoid_roles: List[str],
    seniority_level: str,
) -> List[Dict[str, Any]]:
    """Build top 5-6 high-relevance categories directly from CVAnalyzerAgent output."""
    if not cv_analysis:
        return [
            {
                **c,
                "queries": _clean_queries(c["queries"], avoid_roles=avoid_roles, seniority_level=seniority_level),
            }
            for c in DEFAULT_FOCUSED_CATEGORIES
            if _clean_queries(c["queries"], avoid_roles=avoid_roles, seniority_level=seniority_level)
        ][:6]

    possibilities = list(cv_analysis.get("job_possibilities") or [])
    focused: List[Dict[str, Any]] = []
    seen_titles = set()

    for idx, pos in enumerate(possibilities, start=1):
        role_title = str(pos.get("role_title") or "").strip()
        if not role_title or role_title.lower() in seen_titles:
            continue
        queries = _clean_queries(
            list(pos.get("search_keywords") or [role_title]),
            avoid_roles=avoid_roles,
            seniority_level=seniority_level,
        )
        if not queries:
            continue
        seen_titles.add(role_title.lower())
        focused.append(
            {
                "category": f"{len(focused) + 1}. {role_title}",
                "why_fit": str(pos.get("rationale") or pos.get("fit_strength") or "Aligned with CV"),
                "queries": queries[:2],
            }
        )
        if len(focused) >= 6:
            break

    # Pad up to 5 categories from DEFAULT_FOCUSED_CATEGORIES if CV analysis produced fewer
    if len(focused) < 5:
        for fallback in DEFAULT_FOCUSED_CATEGORIES:
            if len(focused) >= 6:
                break
            q_clean = _clean_queries(
                fallback["queries"],
                avoid_roles=avoid_roles,
                seniority_level=seniority_level,
            )
            if not q_clean:
                continue
            cat_label = fallback["category"].split(". ", 1)[-1]
            if cat_label.lower() in seen_titles:
                continue
            seen_titles.add(cat_label.lower())
            focused.append(
                {
                    "category": f"{len(focused) + 1}. {cat_label}",
                    "why_fit": fallback["why_fit"],
                    "queries": q_clean[:2],
                }
            )

    return focused[:6]


class CategoryAgent(BaseAgent):
    name = "category_planner"
    label = "Category Planner Agent"

    async def run(
        self,
        settings: Dict[str, Any],
        mock_mode: bool,
        cv_analysis: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        self.start_timer()
        self.check_cancelled()

        cv_text: str = settings.get("cv_text", "")
        user_keywords: List[str] = settings.get("keywords", [])
        prompt_override: str = settings.get("prompts", {}).get("category_planner", "")
        cv_keywords: List[str] = list((cv_analysis or {}).get("search_keywords", []))
        core_skills: List[str] = list((cv_analysis or {}).get("core_skills", []))
        cv_context: str = str((cv_analysis or {}).get("search_context_brief", "")).strip()
        cv_possibilities: List[Dict[str, Any]] = list((cv_analysis or {}).get("job_possibilities", []))
        avoid_roles: List[str] = list((cv_analysis or {}).get("avoid_roles", []))
        seniority_level: str = str((cv_analysis or {}).get("seniority_level", "")).strip()

        await self.set_state(
            AgentStatus.RUNNING,
            "Planning top 5-6 high-relevance CV categories...",
            0,
            6,
        )

        cache_key = hashlib.sha256(
            f"{cv_text[:2500]}|{','.join(user_keywords)}|{','.join(cv_keywords[:10])}|"
            f"{','.join(avoid_roles)}|{seniority_level}|{prompt_override}".encode("utf-8")
        ).hexdigest()[:16]

        cached_categories = _CATEGORY_CACHE.get(cache_key)
        if cached_categories is not None:
            categories = cached_categories
            await self.log(f"Loaded {len(categories)} cached focused categories (0 API calls).")
        elif not mock_mode and GEMINI_API_KEY and GEMINI_API_KEY != "your_gemini_api_key_here":
            await self.log("Generating top 5-6 CV-aligned categories with seniority & avoid-role guards...")
            categories = _build_focused_categories_from_cv(cv_analysis, avoid_roles, seniority_level)
            try:
                sys_prompt = prompt_override or (
                    "You are a Focused Career Category Planner for Lahore/Pakistan & Global Remote roles. "
                    "Generate ONLY the top 5 to 6 highest-relevance job categories directly aligned with the "
                    "candidate's core skills, seniority level, and job possibilities. "
                    "NEVER include avoided stacks/roles or mismatched seniority levels. "
                    "Each search query MUST be short (2 to 3 words max) for maximum portal recall."
                )
                possibilities_text = "\n".join(
                    f"- {p.get('role_title')} ({p.get('fit_strength')}): {', '.join(p.get('search_keywords', []))}"
                    for p in cv_possibilities[:6]
                )
                user_msg = (
                    f"CV SEARCH CONTEXT BRIEF:\n{cv_context or 'Not provided'}\n\n"
                    f"SENIORITY LEVEL: {seniority_level or 'Mid-to-Senior'}\n"
                    f"CORE SKILLS: {', '.join(core_skills[:14])}\n"
                    f"AVOID ROLES (HARD EXCLUDE): {', '.join(avoid_roles) or 'None'}\n\n"
                    f"CV POSSIBILITIES:\n{possibilities_text or 'None'}\n\n"
                    f"CANDIDATE CV:\n{cv_text[:2500]}\n\n"
                    f"USER KEYWORDS: {', '.join(user_keywords)}\n"
                    f"CV ANALYZER KEYWORDS: {', '.join(cv_keywords[:10])}\n\n"
                    "Return a JSON array of 5 to 6 objects with keys: "
                    "'category' (string), 'why_fit' (short string), and 'queries' (list of 2 concise 2-3 word job search strings)."
                )
                raw_text = await generate_with_fallback(
                    contents=user_msg,
                    system_instruction=sys_prompt,
                    temperature=0.1,
                    timeout_seconds=20.0,
                )
                if raw_text:
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, list) and len(parsed) >= 4:
                        valid: List[Dict[str, Any]] = []
                        for c in parsed:
                            if isinstance(c, dict) and c.get("category") and isinstance(c.get("queries"), list):
                                cq = _clean_queries(
                                    c["queries"],
                                    avoid_roles=avoid_roles,
                                    seniority_level=seniority_level,
                                )
                                if cq:
                                    valid.append(
                                        {
                                            "category": str(c["category"]).strip(),
                                            "why_fit": str(c.get("why_fit", "")).strip(),
                                            "queries": cq,
                                        }
                                    )
                        if len(valid) >= 4:
                            categories = valid[:6]
                            _CATEGORY_CACHE.set(cache_key, categories)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.log(f"Gemini category planning fallback used ({exc})", level="WARN")
                _CATEGORY_CACHE.set(cache_key, categories)
        else:
            await asyncio.sleep(0.2)
            categories = _build_focused_categories_from_cv(cv_analysis, avoid_roles, seniority_level)
            _CATEGORY_CACHE.set(cache_key, categories)

        all_queries: List[str] = []
        seen_q = set()
        for idx, item in enumerate(categories, start=1):
            self.check_cancelled()
            cat_name = item["category"]
            why_fit = item.get("why_fit", "")
            queries = _clean_queries(
                item.get("queries", []),
                avoid_roles=avoid_roles,
                seniority_level=seniority_level,
            )
            for q in queries:
                if q.lower() not in seen_q:
                    seen_q.add(q.lower())
                    all_queries.append(q)
            await self.log(f"[{idx}/{len(categories)}] {cat_name} ({why_fit}) -> Queries: {', '.join(queries)}")
            await self.set_state(
                AgentStatus.RUNNING,
                f"Prepared category {idx}/{len(categories)}: {cat_name}",
                idx,
                len(categories),
            )

        # Merge cleaned CV-analyzer & user keywords while still honoring avoid_roles & seniority lock
        extra_cleaned = _clean_queries(
            cv_keywords[:8] + user_keywords[:4],
            avoid_roles=avoid_roles,
            seniority_level=seniority_level,
        )
        for kw_clean in extra_cleaned:
            if kw_clean.lower() not in seen_q:
                seen_q.add(kw_clean.lower())
                all_queries.append(kw_clean)

        if GOOGLE_SHEET_WEBHOOK_URL and not mock_mode:
            try:
                async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                    await client.post(
                        GOOGLE_SHEET_WEBHOOK_URL,
                        json={"type": "categories", "categories": categories},
                    )
                await self.log("Synced focused categories to Google Sheet webhook.")
            except Exception as exc:
                await self.log(f"Google Sheet category webhook sync skipped ({exc})", level="WARN")

        await self.set_state(
            AgentStatus.COMPLETED,
            f"Prepared {len(categories)} focused categories ({len(all_queries)} high-hit queries)",
            len(categories),
            len(categories),
        )
        return {"categories": categories, "queries": all_queries}
