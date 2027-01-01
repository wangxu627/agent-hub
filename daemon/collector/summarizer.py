"""Periodic summarization (L1 digests + L2 project cards) and grounded Q&A engine."""

from __future__ import annotations

import datetime
import json
import re
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from .cli_runner import LocalCLIRunner
from .config import CollectorConfig
from .models import ActivityEvent, DigestReport, ProjectCard
from .privacy import INTERNAL_SENTINEL, redact_sensitive_text
from .state_store import CollectorStateStore

COLLEAGUE_EMPTY_SANDBOX_ANSWER = (
    "当前公开沙盒（~/.agenthub/public_sandbox/published/）尚无本人确认发布的公开资料，"
    "同事视角无法读取任何本地未确认记录。"
)


def is_colleague_scope(scope: Optional[str]) -> bool:
    """Fail-closed scope normalization: only explicit owner scopes get private access."""
    return scope not in ("owner", "owner_private")


def _extract_json_block(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    s = text.strip()
    # Strip markdown fences if present
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", s)
    if fence:
        s = fence.group(1).strip()
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(s[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _format_event_line(ev: ActivityEvent) -> str:
    t_str = datetime.datetime.fromtimestamp(ev.occurred_at).strftime("%m-%d %H:%M")
    actions = f" [{', '.join(ev.tool_actions[:4])}]" if ev.tool_actions else ""
    return f"- id={ev.event_id} | {t_str} | {ev.source_agent} | proj={ev.project_name} | vis={ev.visibility}{actions} | {ev.summary[:340]}"


class CollectorSummarizer:
    """Compresses raw L0 ActivityEvents into L1 daily/weekly digests & L2 project cards, and answers questions."""

    def __init__(
        self,
        store: CollectorStateStore,
        config: CollectorConfig,
        runner: Optional[LocalCLIRunner] = None,
    ) -> None:
        self.store = store
        self.config = config
        self.runner = runner or LocalCLIRunner(
            cli_tool=config.cli_tool,
            model=config.model,
            cli_cmd=config.cli_cmd,
            timeout=config.timeout,
            runtime_dir=store.runtime_dir,
        )

    def summarize_date(
        self,
        target_date: Optional[str] = None,
        use_llm: bool = True,
    ) -> DigestReport:
        """Build/refresh L1 daily digest and L2 project cards for target_date (default: today)."""
        date_str = target_date or datetime.date.today().strftime("%Y-%m-%d")
        events = self.store.query_events(date_str=date_str, limit=250)
        if not events:
            # Also include recent lookback events if today has none yet
            min_ts = time.time() - max(1, self.config.lookback_days) * 86400
            events = self.store.query_events(start_ts=min_ts, limit=120)

        existing_cards = self.store.list_project_cards(limit=25)
        parsed: Optional[Dict[str, Any]] = None

        if use_llm and events:
            prompt = self._build_digest_prompt(date_str, events, existing_cards)
            try:
                raw_reply = self.runner.run_prompt(prompt)
                parsed = _extract_json_block(raw_reply)
            except Exception:
                parsed = None

        if parsed:
            vis_updates = parsed.get("visibility_overrides") or {}
            if isinstance(vis_updates, dict):
                clean_vis = {
                    str(k): str(v) for k, v in vis_updates.items() if str(v) in ("public", "private")
                }
            else:
                clean_vis = {}

            self.store.mark_events_summarized([e.event_id for e in events], visibility_updates=clean_vis)

            for raw_card in parsed.get("project_cards") or []:
                if not isinstance(raw_card, dict) or not raw_card.get("project_name"):
                    continue
                pname = str(raw_card["project_name"]).strip()
                ws_match = next((e.workspace_path for e in events if e.project_name == pname and e.workspace_path), "")
                last_ev_ts = max((e.occurred_at for e in events if e.project_name == pname), default=time.time())
                self.store.upsert_project_card(
                    ProjectCard(
                        project_name=pname,
                        workspace_path=ws_match,
                        status=str(raw_card.get("status") or "active"),
                        progress_summary=redact_sensitive_text(str(raw_card.get("progress_summary") or "")),
                        latest_decisions=redact_sensitive_text(str(raw_card.get("latest_decisions") or "")),
                        blockers=redact_sensitive_text(str(raw_card.get("blockers") or "")),
                        recent_artifacts=redact_sensitive_text(str(raw_card.get("recent_artifacts") or "")),
                        visibility=str(raw_card.get("visibility") or "private")
                        if str(raw_card.get("visibility") or "private") in ("public", "private")
                        else "private",
                        last_event_at=last_ev_ts,
                        updated_at=time.time(),
                    )
                )

            pub_md = redact_sensitive_text(str(parsed.get("public_markdown") or "").strip())
            priv_md = redact_sensitive_text(str(parsed.get("private_markdown") or "").strip())
        else:
            pub_md, priv_md, cards = self._deterministic_fallback_digest(events)
            self.store.mark_events_summarized([e.event_id for e in events])
            for c in cards:
                self.store.upsert_project_card(c)

        digest = DigestReport(
            digest_id=f"daily:{date_str}",
            period_type="daily",
            period_key=date_str,
            public_markdown=pub_md,
            private_markdown=priv_md,
            event_count=len(events),
            updated_at=time.time(),
        )
        self.store.upsert_digest(digest)
        self._refresh_weekly_digest(date_str)
        return digest

    def _refresh_weekly_digest(self, ref_date_str: str) -> DigestReport:
        ref_date = datetime.date.fromisoformat(ref_date_str)
        iso_year, iso_week, _ = ref_date.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        week_start = datetime.date.fromisocalendar(iso_year, iso_week, 1)
        week_end = week_start + datetime.timedelta(days=6)

        dailies = [
            d
            for d in self.store.list_digests(period_type="daily", limit=14)
            if week_start.isoformat() <= d.period_key <= week_end.isoformat()
        ]
        dailies.sort(key=lambda d: d.period_key)

        pub_sections: List[str] = []
        priv_sections: List[str] = []
        total_events = 0
        for d in dailies:
            total_events += d.event_count
            if d.public_markdown.strip():
                pub_sections.append(f"### {d.period_key}\n{d.public_markdown.strip()}")
            if d.private_markdown.strip():
                priv_sections.append(f"### {d.period_key}\n{d.private_markdown.strip()}")

        weekly = DigestReport(
            digest_id=f"weekly:{week_key}",
            period_type="weekly",
            period_key=week_key,
            public_markdown="\n\n".join(pub_sections),
            private_markdown="\n\n".join(priv_sections),
            event_count=total_events,
            updated_at=time.time(),
        )
        self.store.upsert_digest(weekly)
        return weekly

    def _build_digest_prompt(
        self,
        date_str: str,
        events: List[ActivityEvent],
        existing_cards: List[ProjectCard],
    ) -> str:
        event_lines: List[str] = []
        budget = 13000
        used = 0
        for ev in sorted(events, key=lambda x: x.occurred_at):
            ln = _format_event_line(ev)
            if used + len(ln) > budget:
                break
            event_lines.append(ln)
            used += len(ln) + 1

        card_lines = [
            f"- {c.project_name} ({c.status}): {c.progress_summary[:200]}"
            for c in existing_cards[:12]
        ]

        return f"""{INTERNAL_SENTINEL}
你是「{self.config.owner_name}」（角色：{self.config.role}）的个人工作记忆蒸馏助手。
汇报风格要求：{self.config.reporting_style}

以下是 {date_str}（及近期活跃记录）从本地多个 AI Agent、Git 仓库和工作记录自动采集的原始活动事件：
{chr(10).join(event_lines)}

已有项目状态卡参考：
{chr(10).join(card_lines) if card_lines else "（暂无）"}

请将上述碎片事件去重、归并并提炼为结构化工作汇总，**严格输出单个 JSON 对象**（不要输出多余解释）：
{{
  "public_markdown": "可直接发给团队/主管的每日工作汇报 Markdown（仅保留研发、产品、运维、需求沟通、技术工具开发等正式工作事项，按【项目/事项】分组，每项写清：推进了什么、产出/Commit/关键结论、后续待办；严格剔除个人理财/持仓/私事/纯聊天寒暄/个人电脑软件安装调试）",
  "private_markdown": "仅主人自己可见的个人上下文备忘 Markdown（如私人事项、个人理财/股票持仓、排查踩坑、敏感路径操作等；若无则留空字符串）",
  "visibility_overrides": {{"event_id": "public 或 private（若事件涉及私人事务/持仓/理财/敏感排查但原 vis=public，请在此改为 private）"}},
  "project_cards": [
    {{
      "project_name": "项目名（与事件中的 proj 一致或合并同项目别名）",
      "status": "active | blocked | done",
      "progress_summary": "一句话总结最新进展",
      "latest_decisions": "关键技术或业务结论（若无则写 暂无）",
      "blockers": "风险或卡点（若无则写 无）",
      "recent_artifacts": "涉及关键文件/分支/Commit/文档",
      "visibility": "public 或 private"
    }}
  ]
}}"""

    @staticmethod
    def _deterministic_fallback_digest(
        events: List[ActivityEvent],
    ) -> Tuple[str, str, List[ProjectCard]]:
        by_proj_pub: Dict[str, List[ActivityEvent]] = defaultdict(list)
        by_proj_priv: Dict[str, List[ActivityEvent]] = defaultdict(list)
        for ev in sorted(events, key=lambda e: e.occurred_at):
            if ev.visibility == "private":
                by_proj_priv[ev.project_name].append(ev)
            else:
                by_proj_pub[ev.project_name].append(ev)

        pub_lines: List[str] = []
        cards: List[ProjectCard] = []
        for proj, items in by_proj_pub.items():
            pub_lines.append(f"### {proj}")
            seen_titles: set[str] = set()
            highlights: List[str] = []
            commits: List[str] = []
            for it in items:
                key = it.title.lower()
                if key in seen_titles and it.source_type != "git_commit":
                    continue
                seen_titles.add(key)
                t_hm = datetime.datetime.fromtimestamp(it.occurred_at).strftime("%H:%M")
                pub_lines.append(f"- `{t_hm}` [{it.source_agent}] {it.summary[:220]}")
                highlights.append(it.title)
                if it.source_type == "git_commit":
                    commits.append(it.title)
            pub_lines.append("")
            cards.append(
                ProjectCard(
                    project_name=proj,
                    workspace_path=next((i.workspace_path for i in items if i.workspace_path), ""),
                    status="active",
                    progress_summary="；".join(highlights[:4])[:400],
                    latest_decisions="（由离线本地摘要生成）",
                    blockers="无",
                    recent_artifacts="；".join(commits[:5])[:300],
                    visibility="private",
                    last_event_at=max(i.occurred_at for i in items),
                    updated_at=time.time(),
                )
            )

        priv_lines: List[str] = []
        for proj, items in by_proj_priv.items():
            priv_lines.append(f"### {proj}")
            for it in items[:15]:
                t_hm = datetime.datetime.fromtimestamp(it.occurred_at).strftime("%H:%M")
                priv_lines.append(f"- `{t_hm}` [{it.source_agent}] {it.summary[:200]}")
            priv_lines.append("")

        return "\n".join(pub_lines).strip(), "\n".join(priv_lines).strip(), cards

    def build_context_bundle(
        self,
        question: str = "",
        scope: str = "owner",
        days: int = 7,
        max_chars: int = 7000,
    ) -> Tuple[str, List[str]]:
        """Assemble grounded context for Q&A with strict colleague/owner isolation.

        Colleague scope NEVER touches L0 events, L1 digests, or L2 cards; it only
        reads owner-confirmed content from <public_sandbox_dir>/published/.
        """
        if is_colleague_scope(scope):
            from ..public_sandbox import read_published_sandbox_context

            sandbox_dir = getattr(self.config, "public_sandbox_dir", "~/.agenthub/public_sandbox")
            published = read_published_sandbox_context(sandbox_dir, max_chars=max_chars)
            return published, []

        cards = self.store.list_project_cards(visibility=None, limit=15)
        dailies = self.store.list_digests(period_type="daily", limit=min(5, max(1, days)))
        hits = (
            self.store.search_events(question, visibility=None, days=days, limit=20)
            if question.strip()
            else self.store.query_events(start_ts=time.time() - days * 86400, visibility=None, limit=20)
        )

        parts: List[str] = []
        if cards:
            parts.append("## 项目状态卡 (L2)")
            for c in cards[:10]:
                parts.append(
                    f"- **{c.project_name}** [{c.status}]: {c.progress_summary}"
                    + (f" | 结论: {c.latest_decisions}" if c.latest_decisions and c.latest_decisions != "无" else "")
                    + (f" | 卡点: {c.blockers}" if c.blockers and c.blockers not in ("无", "暂无") else "")
                )

        if dailies:
            parts.append("\n## 近期工作汇总 (L1)")
            for d in dailies[:3]:
                body = d.public_markdown.strip()
                if d.private_markdown.strip():
                    body += f"\n[个人备忘]\n{d.private_markdown.strip()}"
                if body:
                    parts.append(f"### {d.period_key}\n{body[:1400]}")

        if hits:
            parts.append("\n## 命中原始事实明细 (L0)")
            for ev in hits[:15]:
                t_str = datetime.datetime.fromtimestamp(ev.occurred_at).strftime("%Y-%m-%d %H:%M")
                parts.append(f"- [{t_str} | {ev.source_agent} | {ev.project_name}] {ev.title} :: {ev.summary[:240]}")

        combined = "\n".join(parts).strip()
        if len(combined) > max_chars:
            combined = combined[: max_chars - 24].rstrip() + "\n...(context truncated)"
        return redact_sensitive_text(combined), [h.event_id for h in hits]

    def answer_question(
        self,
        question: str,
        scope: str = "owner",
        days: int = 14,
        use_llm: bool = True,
    ) -> str:
        """Answer a natural-language question over collected work memory with strict scope isolation."""
        scope_norm = "colleague" if is_colleague_scope(scope) else "owner"
        context_text, matched_ids = self.build_context_bundle(question=question, scope=scope_norm, days=days)
        if not context_text:
            if scope_norm == "colleague":
                ans = COLLEAGUE_EMPTY_SANDBOX_ANSWER
                self.store.log_qa(question, scope_norm, ans, [])
                return ans
            ans = "目前记忆库中还没有采集到相关工作记录，请先运行一次采集（--once）。"
            self.store.log_qa(question, scope_norm, ans, [])
            return ans

        if not use_llm:
            ans = context_text
            self.store.log_qa(question, scope_norm, ans, matched_ids)
            return ans

        boundary = (
            "当前提问者是【同事/主管】：只能依据本人已确认发布的公开沙盒内容回答，严禁猜测或泄露任何私人与敏感信息。"
            if scope_norm == "colleague"
            else "当前提问者是【主人本人】（可综合全部已采集记录回答，协助复盘与汇报）。"
        )
        prompt = f"""{INTERNAL_SENTINEL}
你是「{self.config.owner_name}」（角色：{self.config.role}）的工作记忆问答助手。
{boundary}
回答要求：{self.config.reporting_style}。必须严格基于下面给出的记忆事实回答，如实注明时间/项目/来源工具或 Commit，绝不编造未记录的工作。

=== 已采集工作记忆 ===
{context_text}
=== 记忆结束 ===

问题：{question}
请直接给出清晰、准确、可直接使用的答复："""

        try:
            ans = self.runner.run_prompt(prompt)
            if not ans:
                ans = context_text
        except Exception as exc:
            ans = f"[本地 CLI 暂时不可用（{exc}），以下为检索到的原始工作记录]\n\n{context_text}"

        ans = redact_sensitive_text(ans)
        self.store.log_qa(question, scope_norm, ans, matched_ids)
        return ans
