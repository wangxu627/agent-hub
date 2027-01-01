"""Git & Orca Worktree collector."""

from __future__ import annotations

import hashlib
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

from ..models import ActivityEvent
from ..privacy import is_denied_path, redact_sensitive_text
from ..state_store import CollectorStateStore
from .base import BaseCollector, derive_project_name, epoch_to_date, normalize_cwd, parse_timestamp

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run_git(repo_path: Path, args: List[str], timeout: float = 12.0) -> tuple[int, str]:
    try:
        kwargs: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "stdin": subprocess.DEVNULL,
            "check": False,
        }
        if NO_WINDOW:
            kwargs["creationflags"] = NO_WINDOW
        proc = subprocess.run(["git", "-C", str(repo_path), *args], **kwargs)
        return proc.returncode, (proc.stdout or "").rstrip()
    except Exception:
        return 1, ""


class GitCollector(BaseCollector):
    source_name = "git"

    def __init__(
        self,
        workspaces: Optional[List[str]] = None,
        git_author: str = "",
        lookback_days: int = 3,
        home: Optional[Path] = None,
        denied_patterns: Optional[List[str]] = None,
        runtime_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(home=home, denied_patterns=denied_patterns, runtime_dir=runtime_dir)
        self.workspaces = list(workspaces or [])
        self.git_author = git_author.strip()
        self.lookback_days = max(1, int(lookback_days))

    def collect(
        self,
        store: CollectorStateStore,
        since_ts: float = 0.0,
        extra_workspaces: Optional[List[str]] = None,
    ) -> List[ActivityEvent]:
        candidates = list(dict.fromkeys([*self.workspaces, *(extra_workspaces or [])]))
        events: List[ActivityEvent] = []
        seen_commit_repos: set[str] = set()
        seen_worktrees: set[str] = set()

        for raw_ws in candidates:
            if not raw_ws:
                continue
            ws_norm = normalize_cwd(raw_ws)
            ws_path = Path(ws_norm)
            if not ws_path.is_dir() or is_denied_path(ws_norm, self.denied_patterns):
                continue

            rc_wt, wt_root = _run_git(ws_path, ["rev-parse", "--show-toplevel"])
            if rc_wt != 0 or not wt_root:
                continue
            wt_norm = normalize_cwd(wt_root)
            if wt_norm in seen_worktrees:
                continue
            seen_worktrees.add(wt_norm)
            wt_path = Path(wt_norm)

            rc_cd, common_dir = _run_git(wt_path, ["rev-parse", "--git-common-dir"])
            repo_key = str((wt_path / common_dir).resolve()) if rc_cd == 0 and common_dir else wt_norm

            rc_br, branch = _run_git(wt_path, ["rev-parse", "--abbrev-ref", "HEAD"])
            branch_name = branch if rc_br == 0 and branch else "HEAD"
            project_name = derive_project_name(wt_norm)

            # 1. Commits (deduplicated per shared Git object store)
            if repo_key not in seen_commit_repos:
                seen_commit_repos.add(repo_key)
                author = self.git_author
                if not author:
                    rc_e, email = _run_git(wt_path, ["config", "user.email"])
                    if rc_e == 0 and email:
                        author = email.strip()
                log_args = [
                    "log",
                    "--all",
                    f"--since={self.lookback_days} days ago",
                    "--pretty=format:%H\t%at\t%an\t%s\t%D",
                    "-n",
                    "40",
                ]
                if author:
                    log_args.insert(3, f"--author={author}")
                rc_log, log_out = _run_git(wt_path, log_args)
                if rc_log == 0 and log_out:
                    for line in log_out.splitlines():
                        parts = line.split("\t", 4)
                        if len(parts) < 4:
                            continue
                        chash, ts_raw, aname, subject = parts[0], parts[1], parts[2], parts[3]
                        refs = parts[4] if len(parts) > 4 else ""
                        ts = parse_timestamp(ts_raw, fallback=time.time())
                        if since_ts > 0 and ts < since_ts:
                            continue
                        short_h = chash[:8]
                        rc_stat, diff_stat = _run_git(wt_path, ["show", "--stat", "--format=", chash])
                        stat_tail = ""
                        if rc_stat == 0 and diff_stat:
                            stat_lines = [ln.strip() for ln in diff_stat.splitlines() if ln.strip()]
                            stat_tail = " | ".join(stat_lines[-2:]) if stat_lines else ""
                        clean_subj = redact_sensitive_text(subject)
                        events.append(
                            ActivityEvent(
                                event_id=f"git_commit:{hashlib.sha1(f'{repo_key}:{chash}'.encode()).hexdigest()[:20]}",
                                source_type="git_commit",
                                source_agent="git",
                                session_id=chash,
                                project_name=project_name,
                                workspace_path=wt_norm,
                                occurred_at=ts,
                                occurred_date=epoch_to_date(ts),
                                title=f"[Commit {short_h}] {clean_subj}",
                                summary=f"仓库 {project_name} ({branch_name}) 提交：{clean_subj}"
                                + (f" ({stat_tail})" if stat_tail else ""),
                                details=redact_sensitive_text(
                                    f"Author: {aname}\nRefs: {refs}\nCommit: {chash}\n{diff_stat[:800]}"
                                ),
                                tool_actions=[f"git:commit:{short_h}"],
                                visibility="private",
                                raw_ref=wt_norm,
                                created_at=time.time(),
                            )
                        )

            # 2. Uncommitted working tree changes (captures active WIP worktrees)
            rc_st, st_out = _run_git(wt_path, ["status", "--short"])
            if rc_st == 0 and st_out:
                changed = [ln.rstrip() for ln in st_out.splitlines() if ln.strip()]
                if changed:
                    now = time.time()
                    today = epoch_to_date(now)
                    wt_hash = hashlib.sha1(f"{wt_norm}:{today}".encode("utf-8")).hexdigest()[:16]
                    def _clean_status_name(line: str) -> str:
                        s = line.strip()
                        parts = s.split(None, 1)
                        return parts[1] if len(parts) == 2 else s

                    events.append(
                        ActivityEvent(
                            event_id=f"git_status:{wt_hash}",
                            source_type="git_status",
                            source_agent="git",
                            session_id=branch_name,
                            project_name=project_name,
                            workspace_path=wt_norm,
                            occurred_at=now,
                            occurred_date=today,
                            title=f"[WIP {branch_name}] {len(changed)} 个未提交改动",
                            summary=redact_sensitive_text(
                                f"分支 `{branch_name}` 有 {len(changed)} 个进行中改动：{', '.join(_clean_status_name(c) for c in changed[:6])}"
                            ),
                            details=redact_sensitive_text("\n".join(changed[:40])),
                            tool_actions=[f"git:wip:{branch_name}"],
                            visibility="private",
                            raw_ref=wt_norm,
                            created_at=now,
                        )
                    )

        if events:
            store.upsert_events(events)
        return events
