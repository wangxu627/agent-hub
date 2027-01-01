"""Local Work Ledger collector & context loader for AgentHub personal digital twins."""

from __future__ import annotations

import argparse
import datetime
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


def load_yaml_config(config_path: Optional[str]) -> Dict[str, Any]:
    if not config_path:
        return {}
    path = Path(config_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Config root must be a YAML mapping: {config_path}")
    return data


def _run_git(repo_path: Path, args: List[str], timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def is_git_repo(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / ".git").exists():
        return True
    rc, out, _ = _run_git(path, ["rev-parse", "--is-inside-work-tree"])
    return rc == 0 and out.lower() == "true"


def get_git_author_email(repo_path: Path) -> str:
    rc, out, _ = _run_git(repo_path, ["config", "user.email"])
    if rc == 0 and out:
        return out.strip()
    rc, out, _ = _run_git(repo_path, ["config", "user.name"])
    return out.strip() if rc == 0 and out else ""


def collect_repo_activity(
    repo_path: Path,
    lookback_days: int = 2,
    git_author: str = "",
) -> Dict[str, Any]:
    repo_path = repo_path.expanduser().resolve()
    author = (git_author or "").strip() or get_git_author_email(repo_path)

    rc_branch, branch, _ = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch_name = branch if rc_branch == 0 and branch else "HEAD"

    log_args = [
        "log",
        f"--since={max(1, int(lookback_days))} days ago",
        "--pretty=format:%ad | %h | %s",
        "--date=short",
    ]
    if author:
        log_args.insert(2, f"--author={author}")
    rc_log, log_out, log_err = _run_git(repo_path, log_args)
    commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()] if rc_log == 0 and log_out else []

    rc_status, status_out, _ = _run_git(repo_path, ["status", "--short"])
    changes = [ln.rstrip() for ln in status_out.splitlines() if ln.strip()] if rc_status == 0 and status_out else []

    return {
        "name": repo_path.name,
        "path": str(repo_path),
        "branch": branch_name,
        "author": author,
        "commits": commits,
        "changes": changes,
        "log_error": log_err if rc_log != 0 else "",
    }


def render_daily_markdown(
    date_str: str,
    activities: List[Dict[str, Any]],
    lookback_days: int = 2,
) -> str:
    lines: List[str] = [
        f"# Work Ledger - {date_str}",
        "",
        f"Generated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (lookback={lookback_days}d)",
        "",
    ]
    if not activities:
        lines.append("_No valid git workspaces found._")
        lines.append("")
        return "\n".join(lines)

    for act in activities:
        lines.append(f"## Repo: {act['name']}")
        lines.append(f"- Path: `{act['path']}`")
        lines.append(f"- Branch: `{act['branch']}`")
        if act.get("author"):
            lines.append(f"- Author: `{act['author']}`")
        lines.append("")
        lines.append("### Recent Commits")
        if act["commits"]:
            for c in act["commits"]:
                lines.append(f"- {c}")
        else:
            lines.append("- (no recent commits)")
        lines.append("")
        lines.append("### Working Tree (`git status --short`)")
        if act["changes"]:
            lines.append("```text")
            lines.extend(act["changes"][:50])
            if len(act["changes"]) > 50:
                lines.append(f"... ({len(act['changes']) - 50} more)")
            lines.append("```")
        else:
            lines.append("- (clean working tree)")
        lines.append("")
    return "\n".join(lines)


def collect_work_ledger(
    workspaces: List[str],
    ledger_dir: str = "~/.agenthub/ledger",
    lookback_days: int = 2,
    git_author: str = "",
    target_date: Optional[str] = None,
) -> Path:
    base_dir = Path(ledger_dir).expanduser()
    daily_dir = base_dir / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)

    date_str = target_date or datetime.date.today().strftime("%Y-%m-%d")
    activities: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()

    for raw_ws in workspaces:
        if not raw_ws or not str(raw_ws).strip():
            continue
        ws_path = Path(str(raw_ws)).expanduser()
        if not ws_path.exists():
            continue
        resolved = str(ws_path.resolve())
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        if is_git_repo(ws_path):
            activities.append(collect_repo_activity(ws_path, lookback_days=lookback_days, git_author=git_author))

    content = render_daily_markdown(date_str, activities, lookback_days=lookback_days)
    out_path = daily_dir / f"{date_str}.md"
    out_path.write_text(content, encoding="utf-8")
    return out_path


def load_recent_ledger_context(
    ledger_dir: Optional[str] = None,
    lookback_days: int = 2,
    max_chars: int = 4000,
    scope: str = "owner_private",
    query: str = "",
    collector_dir: Optional[str] = None,
    public_sandbox_dir: Optional[str] = None,
) -> str:
    """Load recent work context for Q&A with strict colleague/owner isolation.

    - owner / owner_private: read full local ledger (L2/L1) and collector memory (L0).
    - colleague / colleague_public (and any unknown/fail-closed value): NEVER touch
      ledger_dir or collector_dir; only return owner-confirmed published sandbox content.
    """
    if max_chars <= 0:
        return ""

    scope_norm = "owner_private" if scope in ("owner", "owner_private") else "colleague_public"
    if scope_norm != "owner_private":
        try:
            from .public_sandbox import read_published_sandbox_context
        except Exception:
            return ""
        return read_published_sandbox_context(public_sandbox_dir, max_chars=max_chars)

    if not ledger_dir and not collector_dir:
        return ""

    sections: List[str] = []
    daily_sections: List[str] = []

    if ledger_dir:
        base_dir = Path(ledger_dir).expanduser()
        if base_dir.exists():
            active_tasks_path = base_dir / "active_tasks.md"
            if active_tasks_path.is_file():
                try:
                    active_text = active_tasks_path.read_text(encoding="utf-8", errors="replace").strip()
                    if active_text:
                        sections.append(f"## Active Tasks ({active_tasks_path.name})\n{active_text}")
                except Exception:
                    pass

            daily_dir = base_dir / "daily"
            if daily_dir.is_dir():
                daily_files = sorted(daily_dir.glob("*.md"), key=lambda p: p.name, reverse=True)
                for p in daily_files[: max(1, int(lookback_days))]:
                    try:
                        txt = p.read_text(encoding="utf-8", errors="replace").strip()
                        if txt:
                            daily_sections.append(txt)
                    except Exception:
                        continue

    if collector_dir:
        col_dir = Path(collector_dir).expanduser()
        col_db = col_dir / "memory.db"
        if col_db.is_file():
            try:
                from .collector.config import CollectorConfig
                from .collector.state_store import CollectorStateStore
                from .collector.summarizer import CollectorSummarizer

                store = CollectorStateStore(col_dir)
                summarizer = CollectorSummarizer(
                    store,
                    CollectorConfig(
                        data_dir=str(col_dir),
                        public_sandbox_dir=(
                            str(public_sandbox_dir)
                            if public_sandbox_dir
                            else "~/.agenthub/public_sandbox"
                        ),
                    ),
                )
                bundle, _ = summarizer.build_context_bundle(
                    question=query,
                    scope="owner_private",
                    days=max(1, int(lookback_days)),
                    max_chars=max(1000, max_chars - 400),
                )
                if bundle:
                    sections.append(f"## 本地多源工作记忆 ({scope_norm})\n{bundle}")
            except Exception:
                pass

    sections.extend(daily_sections)
    combined = "\n\n---\n\n".join(sections).strip()
    if not combined:
        return ""

    try:
        from .collector.privacy import redact_sensitive_text

        combined = redact_sensitive_text(combined)
    except Exception:
        pass

    if len(combined) > max_chars:
        suffix = "\n...(ledger truncated)"
        if max_chars <= len(suffix):
            combined = combined[:max_chars]
        else:
            combined = combined[: max_chars - len(suffix)].rstrip() + suffix
    return combined


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AgentHub Local Work Ledger Collector")
    parser.add_argument("--config", default=None, help="Path to agent.yaml config file")
    parser.add_argument("--ledger-dir", default=None, help="Override ledger_dir")
    parser.add_argument("--lookback-days", type=int, default=None, help="Override lookback_days")
    parser.add_argument("--git-author", default=None, help="Override git_author")
    parser.add_argument("--workspaces", nargs="*", default=None, help="Override workspace paths")
    parser.add_argument("--date", default=None, help="Target date YYYY-MM-DD (default: today)")
    args = parser.parse_args(argv)

    cfg = load_yaml_config(args.config) if args.config else {}
    wl_cfg = cfg.get("work_ledger") if isinstance(cfg.get("work_ledger"), dict) else {}

    ledger_dir = args.ledger_dir or wl_cfg.get("ledger_dir") or os.path.join("~", ".agenthub", "ledger")
    lookback_days = (
        args.lookback_days
        if args.lookback_days is not None
        else int(wl_cfg.get("lookback_days", 2))
    )
    git_author = args.git_author if args.git_author is not None else str(wl_cfg.get("git_author") or "")
    if args.workspaces is not None:
        workspaces = args.workspaces
    else:
        raw_ws = wl_cfg.get("workspaces")
        if isinstance(raw_ws, list) and raw_ws:
            workspaces = [str(w) for w in raw_ws]
        elif cfg.get("cwd"):
            workspaces = [str(cfg["cwd"])]
        else:
            workspaces = [os.getcwd()]

    out_path = collect_work_ledger(
        workspaces=workspaces,
        ledger_dir=ledger_dir,
        lookback_days=lookback_days,
        git_author=git_author,
        target_date=args.date,
    )
    print(f"[WorkLedger] Wrote {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
