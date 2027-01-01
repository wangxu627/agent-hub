"""Git Worktree isolation manager for AgentHub Phase 3 sandbox preprocessing."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set, Tuple

PREP_KEYWORDS_RE = re.compile(
    r"(修复|排查|修改|重构|实现|补丁|单测|单元测试|提交|改动|bug|fix|patch|refactor|implement|test|diff|pr\b)",
    re.IGNORECASE,
)
WRITE_INTENT_RE = re.compile(
    r"(修复|修改|重构|实现|写入|删除|创建|补丁|改代码|\bfix\b|\bpatch\b|\brefactor\b|\bimplement\b|\bwrite\b|\bedit\b|\bdelete\b|\bcommit\b|\bpush\b)",
    re.IGNORECASE,
)


def is_preprocessing_task(text: str) -> bool:
    """Return True if the prompt looks like a code modification or bug investigation task."""
    return bool(text and PREP_KEYWORDS_RE.search(text))


def is_write_request(text: str) -> bool:
    """Return True if the message requests code edits or write actions (not a read-only consultation)."""
    return bool(text and WRITE_INTENT_RE.search(text))


def worktree_prep_allowed(execution_tier: str, disclosure_scope: str) -> bool:
    """Real-repo worktrees are owner private chats only. Colleagues and group rooms never qualify."""
    return execution_tier == "owner" and disclosure_scope == "owner_private"


@dataclass
class WorktreeInfo:
    task_id: str
    branch_name: str
    worktree_path: Path
    repo_root: Path


def _run_git(cwd: Path, args: List[str], timeout: float = 20.0) -> Tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def resolve_git_root(path: Optional[str]) -> Optional[Path]:
    candidate = Path(path or os.getcwd()).expanduser()
    if not candidate.exists():
        return None
    rc, out, _ = _run_git(candidate, ["rev-parse", "--show-toplevel"])
    if rc == 0 and out:
        return Path(out)
    return None


class WorktreeManager:
    """Manages per-task isolated git worktrees under <worktree_root>/<task_id>."""

    def __init__(
        self,
        repo_dir: Optional[str] = None,
        worktree_root: Optional[str] = None,
    ) -> None:
        self.repo_dir = Path(repo_dir or os.getcwd()).expanduser()
        self.worktree_root = Path(
            worktree_root or os.path.join(os.path.expanduser("~"), ".agenthub", "worktrees")
        ).expanduser()

    def create_worktree(self, task_id: str) -> WorktreeInfo:
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", task_id.strip()) or f"task-{int(time.time())}"
        repo_root = resolve_git_root(str(self.repo_dir))
        if repo_root is None:
            raise RuntimeError(f"Not a git repository: {self.repo_dir}")

        self.worktree_root.mkdir(parents=True, exist_ok=True)
        wt_path = self.worktree_root / safe_id
        branch_name = f"agent-prep/{safe_id}"

        if wt_path.exists():
            return WorktreeInfo(
                task_id=safe_id,
                branch_name=branch_name,
                worktree_path=wt_path,
                repo_root=repo_root,
            )

        # Check if branch already exists; if so, attach without -b or replace suffix
        rc_ref, _, _ = _run_git(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"])
        if rc_ref == 0:
            rc, _, err = _run_git(repo_root, ["worktree", "add", str(wt_path), branch_name])
        else:
            rc, _, err = _run_git(repo_root, ["worktree", "add", "-b", branch_name, str(wt_path), "HEAD"])

        if rc != 0:
            raise RuntimeError(f"Failed to create git worktree '{wt_path}': {err}")

        return WorktreeInfo(
            task_id=safe_id,
            branch_name=branch_name,
            worktree_path=wt_path,
            repo_root=repo_root,
        )

    @staticmethod
    def collect_diff_summary(worktree_path: Path | str) -> Tuple[str, str]:
        wt = Path(worktree_path)
        if not wt.exists():
            return "", ""
        rc_s, status_out, _ = _run_git(wt, ["status", "--short"])
        rc_d, diff_out, _ = _run_git(wt, ["diff", "--stat"])
        return (status_out if rc_s == 0 else ""), (diff_out if rc_d == 0 else "")

    def remove_worktree(self, task_id: str, delete_branch: bool = False) -> bool:
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", task_id.strip())
        wt_path = self.worktree_root / safe_id
        branch_name = f"agent-prep/{safe_id}"
        repo_root = resolve_git_root(str(self.repo_dir))

        removed = False
        if repo_root and wt_path.exists():
            rc, _, _ = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)])
            removed = rc == 0
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
            removed = True
        if repo_root:
            _run_git(repo_root, ["worktree", "prune"])
            if delete_branch:
                _run_git(repo_root, ["branch", "-D", branch_name])
        return removed

    def list_worktrees(self) -> List[Path]:
        if not self.worktree_root.is_dir():
            return []
        return sorted([p for p in self.worktree_root.iterdir() if p.is_dir()])

    def cleanup_expired(
        self,
        max_age_days: int = 7,
        resolved_task_ids: Optional[Set[str]] = None,
        delete_branch: bool = False,
    ) -> List[str]:
        if not self.worktree_root.is_dir():
            return []
        cutoff = time.time() - max(0, int(max_age_days)) * 86400
        cleaned: List[str] = []
        for p in self.list_worktrees():
            tid = p.name
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            should_clean = mtime <= cutoff or (resolved_task_ids is not None and tid in resolved_task_ids)
            if should_clean:
                if self.remove_worktree(tid, delete_branch=delete_branch):
                    cleaned.append(tid)
        return cleaned


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AgentHub Git Worktree Manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List managed worktrees")
    p_list.add_argument("--repo", default=os.getcwd())
    p_list.add_argument("--root", default=None)

    p_clean = sub.add_parser("cleanup", help="Cleanup expired worktrees")
    p_clean.add_argument("--repo", default=os.getcwd())
    p_clean.add_argument("--root", default=None)
    p_clean.add_argument("--max-age-days", type=int, default=7)
    p_clean.add_argument("--delete-branch", action="store_true")

    args = parser.parse_args(argv)
    mgr = WorktreeManager(repo_dir=args.repo, worktree_root=args.root)

    if args.cmd == "list":
        items = mgr.list_worktrees()
        for item in items:
            print(item)
        print(f"Total: {len(items)}")
        return 0

    if args.cmd == "cleanup":
        cleaned = mgr.cleanup_expired(max_age_days=args.max_age_days, delete_branch=args.delete_branch)
        print(f"[WorktreeManager] Cleaned {len(cleaned)} worktree(s): {cleaned}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
