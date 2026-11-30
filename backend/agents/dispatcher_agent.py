import html
from typing import Any, Dict, List

import httpx

from agents.base import BaseAgent
from config import GOOGLE_SHEET_WEBHOOK_URL, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from database import save_job
from models import AgentStatus


class DispatcherAgent(BaseAgent):
    name = "dispatcher"
    label = "Dispatcher Agent"

    async def run(
        self,
        run_id: int,
        all_evaluated: List[Dict[str, Any]],
        kits: List[Dict[str, Any]],
        settings: Dict[str, Any],
    ) -> Dict[str, Any]:
        self.start_timer()
        self.check_cancelled()

        kit_by_url = {k["url"]: k for k in kits}
        total = len(all_evaluated)

        await self.set_state(
            AgentStatus.RUNNING,
            f"Saving {total} evaluated records to SQLite",
            0,
            total,
        )

        saved_shortlisted = 0
        saved_total = 0

        for idx, job in enumerate(all_evaluated, start=1):
            self.check_cancelled()
            record = kit_by_url.get(job["url"], job)
            record["run_id"] = run_id
            inserted_id = save_job(record)
            if inserted_id:
                saved_total += 1
                if record.get("shortlisted"):
                    saved_shortlisted += 1
            await self.set_state(
                AgentStatus.RUNNING,
                f"Persisting {record['title']} @ {record['company']}",
                idx,
                total,
            )

        await self.log(
            f"Saved {saved_total} jobs to SQLite ({saved_shortlisted} shortlisted application kits)."
        )

        # Optional Telegram digest
        telegram_enabled = bool(settings.get("telegram_enabled", False))
        telegram_sent = False

        if telegram_enabled and kits:
            if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
                await self.set_state(
                    AgentStatus.RUNNING,
                    "Sending Telegram digest",
                    total,
                    total,
                )
                top_matches = sorted(kits, key=lambda x: x["match_score"], reverse=True)[:5]
                lines = [f"<b>Job Hunter Lahore — {len(kits)} New Match(es)</b>\n"]
                for m in top_matches:
                    safe_title = html.escape(str(m.get("title", "")))
                    safe_company = html.escape(str(m.get("company", "")))
                    safe_work_type = html.escape(str(m.get("work_type", "On-site")))
                    safe_trust = html.escape(str(m.get("trust_badge", "Medium")))
                    safe_bucket = html.escape(str(m.get("job_bucket", "core_match")))
                    safe_reason = html.escape(str(m.get("fit_reason", "")))
                    safe_url = html.escape(str(m.get("url", "")), quote=True)
                    score_val = float(m.get("match_score", 0.0))
                    score_str = f"{score_val:.1f}/100" if score_val > 10.0 else f"{score_val:.1f}/10"
                    lines.append(
                        f"• <b>{safe_title}</b> @ {safe_company} "
                        f"({score_str} · {safe_work_type} · Bucket: <b>{safe_bucket}</b> · Trust: <b>{safe_trust}</b>)\n"
                        f"  <i>{safe_reason}</i>\n"
                        f"  <a href=\"{safe_url}\">Apply Link</a>"
                    )
                text = "\n\n".join(lines)
                try:
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        resp = await client.post(
                            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                            json={
                                "chat_id": TELEGRAM_CHAT_ID,
                                "text": text,
                                "parse_mode": "HTML",
                                "disable_web_page_preview": True,
                            },
                        )
                        if resp.status_code == 200:
                            telegram_sent = True
                            await self.log("Telegram digest sent successfully.")
                        else:
                            await self.log(
                                f"Telegram API returned {resp.status_code}: {resp.text[:200]}",
                                level="WARN",
                            )
                except Exception as exc:
                    await self.log(f"Telegram dispatch failed: {exc}", level="WARN")
            else:
                await self.log(
                    "Telegram toggle is ON, but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set in .env.",
                    level="WARN",
                )

        # Optional Google Sheets Webhook sync (persistent Google Drive storage)
        sheets_synced = 0
        if GOOGLE_SHEET_WEBHOOK_URL and kits:
            try:
                async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                    for kit in kits:
                        sheet_payload = {
                            **kit,
                            "job_bucket": str(kit.get("job_bucket", "core_match")),
                            "trust_badge": str(kit.get("trust_badge", "Medium")),
                            "trust_score": int(kit.get("trust_score", 50)),
                        }
                        resp = await client.post(GOOGLE_SHEET_WEBHOOK_URL, json=sheet_payload)
                        if resp.status_code == 200:
                            sheets_synced += 1
                await self.log(f"Synced {sheets_synced}/{len(kits)} shortlisted kits to Google Sheets.")
            except Exception as exc:
                await self.log(f"Google Sheets webhook warning: {exc}", level="WARN")

        await self.set_state(
            AgentStatus.COMPLETED,
            f"Saved {saved_shortlisted} kits"
            + (" · Sheets synced" if sheets_synced else "")
            + (" · Telegram sent" if telegram_sent else ""),
            total,
            total,
        )
        return {
            "saved_total": saved_total,
            "saved_shortlisted": saved_shortlisted,
            "sheets_synced": sheets_synced,
            "telegram_sent": telegram_sent,
        }
