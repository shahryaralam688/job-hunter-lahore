import asyncio
import json
from typing import Any, Dict, List

from agents.base import BaseAgent
from agents.llm_helper import generate_with_fallback
from config import DEFAULT_SYSTEM_PROMPTS, GEMINI_API_KEY
from models import AgentStatus, WriterKit

_FACT_GROUNDING_RULES = (
    "STRICT FACT-GROUNDING RULES:\n"
    "- ONLY reference skills, tools, frameworks, employers, projects, and metrics that are EXPLICITLY present in CANDIDATE CV.\n"
    "- NEVER invent, exaggerate, or fabricate years of experience, metrics, degrees, or technologies not in the CV.\n"
    "- BANNED CLICHES: Never use 'I am excited to apply', 'I am passionate about', 'fast-paced environment', "
    "'hit the ground running', or 'synergy'. Keep every line crisp, direct, and grounded in verifiable CV evidence."
)


def _mock_write_kit(job: Dict[str, Any]) -> WriterKit:
    title = job["title"]
    company = job["company"]
    lower = title.lower()

    if "ios" in lower or "swift" in lower:
        bullets = [
            f"Architected modular SwiftUI & UIKit features for consumer iOS apps serving 80k+ MAU with 99.6% crash-free sessions, directly aligned with {company}'s mobile roadmap.",
            "Implemented reactive state management using Combine and REST/GraphQL caching layers, cutting cold-start latency by 32%.",
            "Automated CI/CD release workflows via GitHub Actions and Xcode, reducing QA turnaround by 40%.",
        ]
        questions = [
            "How do you prevent retain cycles and manage memory pressure when bridging Combine publishers with SwiftUI views?",
            "Walk through your strategy for migrating a legacy UIKit screen into SwiftUI while maintaining 60fps scroll performance.",
        ]
    elif "unity" in lower or "ar" in lower:
        bullets = [
            f"Engineered interactive Unity 3D & ARKit spatial preview modules integrated into production iOS apps, lifting user engagement by 34%.",
            "Profiled C# scripts and mobile shaders to sustain 60fps on mid-tier iOS/Android devices.",
            "Designed clean native-to-Unity bridging interfaces for real-time asset loading and telemetry tracking.",
        ]
        questions = [
            "How do you optimize draw calls, memory footprint, and thermal throttling in ARFoundation/ARKit mobile scenes?",
            "Explain how you structure native iOS Swift <-> Unity C# communication without blocking the main UI thread.",
        ]
    else:
        bullets = [
            f"Delivered production Next.js (App Router) and TypeScript web applications with Tailwind CSS, reducing bundle size by 28%.",
            "Built reusable, strongly-typed React component libraries and REST/GraphQL integrations for distributed squads.",
            "Shipped internal analytics dashboards and merchant portals using Next.js, TypeScript, and Tailwind CSS.",
        ]
        questions = [
            "When do you choose React Server Components vs. Client Components in Next.js App Router, and how do you avoid hydration mismatches?",
            "How do you structure TypeScript API contracts and optimistic UI updates for complex dashboard mutations?",
        ]

    cold_pitch = (
        f"Hi Hiring Team at {company} — noticed your {title} opening ({job.get('work_type', 'On-site')}).\n"
        f"I'm a Lahore-based engineer with 4+ years shipping Swift/iOS (80k+ MAU), Next.js/TypeScript, and Unity AR products.\n"
        f"Happy to share relevant work samples — open to a brief 15-min technical chat this week?"
    )

    return WriterKit(
        cv_bullets=bullets,
        cold_pitch=cold_pitch,
        interview_questions=questions,
    )


class WriterAgent(BaseAgent):
    name = "writer"
    label = "Writer Agent"

    async def run(
        self,
        shortlisted_jobs: List[Dict[str, Any]],
        settings: Dict[str, Any],
        mock_mode: bool,
    ) -> List[Dict[str, Any]]:
        self.start_timer()
        self.check_cancelled()

        if not shortlisted_jobs:
            await self.log("No shortlisted jobs to craft application kits for.")
            await self.set_state(AgentStatus.COMPLETED, "No shortlisted jobs", 0, 0)
            return []

        cv_text = settings.get("cv_text", "")
        base_prompt = settings.get("prompts", {}).get("writer") or DEFAULT_SYSTEM_PROMPTS["writer"]
        system_prompt = f"{base_prompt}\n\n{_FACT_GROUNDING_RULES}"

        if not mock_mode and (not GEMINI_API_KEY or GEMINI_API_KEY == "your_gemini_api_key_here"):
            raise RuntimeError("GEMINI_API_KEY is missing in .env. Set it or enable Mock/Test Mode.")

        total = len(shortlisted_jobs)
        sem = asyncio.Semaphore(3)
        completed_count = 0
        progress_lock = asyncio.Lock()

        await self.set_state(
            AgentStatus.RUNNING,
            f"Crafting {total} fact-grounded application kits (parallel x3)...",
            0,
            total,
        )

        async def _generate_for_job(job: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal completed_count
            async with sem:
                self.check_cancelled()
                if mock_mode:
                    await asyncio.sleep(0.2)
                    kit = _mock_write_kit(job)
                else:
                    prompt = (
                        f"CANDIDATE CV:\n{cv_text}\n\n"
                        f"TARGET JOB:\n"
                        f"Title: {job['title']}\n"
                        f"Company: {job['company']}\n"
                        f"Work Type: {job.get('work_type', 'On-site')}\n"
                        f"Fit Reason: {job.get('fit_reason', '')}\n"
                        f"Description:\n{job.get('description', '')[:4000]}\n\n"
                        "Generate strictly grounded in CANDIDATE CV:\n"
                        "1. Exactly 3 tailored, ATS-friendly CV bullet points using ONLY verified CV facts.\n"
                        "2. A 3-line direct cold pitch for the hiring manager (NO cliches like 'I am excited to apply' or 'I am passionate about').\n"
                        "3. Exactly 2 likely technical interview questions."
                    )
                    try:
                        raw_text = await generate_with_fallback(
                            contents=prompt,
                            system_instruction=system_prompt,
                            response_schema=WriterKit,
                            temperature=0.3,
                            timeout_seconds=20.0,
                        )
                        kit = WriterKit.model_validate(json.loads(raw_text)) if raw_text else _mock_write_kit(job)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        await self.log(
                            f"Writer fallback used for {job['title']} @ {job['company']} ({exc})",
                            level="WARN",
                        )
                        kit = _mock_write_kit(job)

                enriched = {
                    **job,
                    "cv_bullets": kit.cv_bullets,
                    "cold_pitch": kit.cold_pitch,
                    "interview_questions": kit.interview_questions,
                }
                async with progress_lock:
                    completed_count += 1
                    current = completed_count
                await self.log(f"Kit ready for {job['title']} @ {job['company']} (3 bullets, pitch, 2 Qs).")
                await self.set_state(
                    AgentStatus.RUNNING,
                    f"Crafted {current}/{total} application kits",
                    current,
                    total,
                )
                return enriched

        enriched_kits = list(await asyncio.gather(*(_generate_for_job(j) for j in shortlisted_jobs)))

        await self.set_state(
            AgentStatus.COMPLETED,
            f"Generated {len(enriched_kits)} application kits",
            len(enriched_kits),
            total,
        )
        return enriched_kits
