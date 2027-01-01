"""Owner-confirmed public sandbox lifecycle management for AgentHub colleagues.

Directory layout (~/.agenthub/public_sandbox/):
- policy.md        : 3-tier curation policy template (facts / judgement / private)
- drafts/          : unreviewed drafts (owner only; never readable by colleagues)
- published/       : owner-confirmed public markdown (the ONLY colleague-readable area)
- manifest.json    : sha256 + confirmation metadata for every published file
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .collector.privacy import (
    hard_redact_text,
    load_user_privacy_rules,
    redact_local_paths,
    redact_sensitive_text,
    scan_privacy_warnings,
)

POLICY_TEMPLATE = """# 公开沙盒策展规则（policy.md）

本文件定义把个人工作记忆提炼成「同事可读公开资料」时的三分法边界。
主人可随时按个人意愿修改本文件；自动策展与人工确认均以本文件为准则。

## 一、允许进入草稿的【事实层】
- 可公开验证的模块进展、已完成事项。
- 已经对外发布的公开接口变更、版本节奏。
- 明确的、已同步给相关方的阻塞依赖与对接人角色（不含私人联系方式）。

## 二、默认剥离的【判断层】
- 对方案优劣的私下评价、未经讨论的个人倾向。
- 未定排期倾向、尚未与团队同步的猜测。
- 对他人或跨团队的主观评价。
（除非主人在确认草稿时主动保留，否则不得写入对外公开内容。）

## 三、绝对禁止的【私域层】
- 密钥、Token、密码等任何凭据。
- 本机绝对路径、内部主机名与账号信息。
- 薪资绩效、人事变动、面试简历等个人隐私。
- 私人事务、个人资产投资记录与内部项目代号。

## 使用说明
1. 自动策展只允许把草稿写入 `drafts/`。
2. `published/` 是同事唯一可读目录，任何文件必须经本人显式确认发布并登记 `manifest.json`。
3. 如发现误发布，可立即执行 `revoke` 或使用桌面 GUI 的「撤下此公开文档」。
"""


def default_sandbox_dir() -> Path:
    """Resolve the default public sandbox path dynamically (respects HOME changes)."""
    return Path.home() / ".agenthub" / "public_sandbox"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_md_name(name: str) -> str:
    raw = str(name or "").strip().replace("\\", "/")
    base = Path(raw).name
    if not base or base in (".", ".."):
        base = "draft.md"
    if not base.lower().endswith(".md"):
        base += ".md"
    return base


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PublicSandboxManager:
    """Manages the public sandbox directory, draft import, owner confirmation, and revoke."""

    def __init__(
        self,
        sandbox_dir: Optional[str | Path] = None,
        privacy_file: Optional[str | Path] = None,
    ) -> None:
        self.privacy_file = privacy_file
        self.sandbox_dir = (
            Path(sandbox_dir).expanduser() if sandbox_dir else default_sandbox_dir()
        )
        self.drafts_dir = self.sandbox_dir / "drafts"
        self.published_dir = self.sandbox_dir / "published"
        self.policy_path = self.sandbox_dir / "policy.md"
        self.manifest_path = self.sandbox_dir / "manifest.json"
        self._ensure_structure()

    # -- Structure & manifest ------------------------------------------------
    def _ensure_structure(self) -> None:
        self.sandbox_dir.mkdir(parents=True, exist_ok=True)
        self.published_dir.mkdir(parents=True, exist_ok=True)
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.drafts_dir, 0o700)
        except OSError:
            pass
        if not self.policy_path.is_file():
            self.policy_path.write_text(POLICY_TEMPLATE, encoding="utf-8")
        if not self.manifest_path.is_file():
            self._save_manifest({"version": 1, "files": {}})

    def init(self) -> Path:
        self._ensure_structure()
        return self.sandbox_dir

    def _load_manifest(self) -> Dict[str, Any]:
        if not self.manifest_path.is_file():
            return {"version": 1, "files": {}}
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return {"version": 1, "files": {}}
        if not isinstance(data, dict):
            return {"version": 1, "files": {}}
        files = data.get("files")
        if not isinstance(files, dict):
            data["files"] = {}
        data.setdefault("version", 1)
        return data

    def _save_manifest(self, data: Dict[str, Any]) -> None:
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    # -- Sanitization --------------------------------------------------------
    def _rules(self, privacy_rules: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if isinstance(privacy_rules, dict):
            return privacy_rules
        return load_user_privacy_rules(self.privacy_file)

    def sanitize_public_text(
        self,
        content: str,
        privacy_rules: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, List[str]]:
        """Apply hard redaction and return (clean_text, hard_block_warnings)."""
        rules = self._rules(privacy_rules)
        warnings = scan_privacy_warnings(content or "", rules)
        clean = hard_redact_text(content or "", rules)
        return clean, warnings

    # -- Drafts (never colleague-visible) -----------------------------------
    def create_draft_from_markdown(
        self,
        name: str,
        content: str,
        privacy_rules: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """Create/update an unreviewed draft under drafts/ with hard redaction applied."""
        safe_name = _safe_md_name(name)
        clean, warnings = self.sanitize_public_text(content, privacy_rules)
        if warnings:
            header = "\n".join(f"> [隐私扫描告警] {w}" for w in warnings)
            clean = f"{header}\n\n{clean}"
        target = self.drafts_dir / safe_name
        target.write_text(clean, encoding="utf-8")
        return target

    def list_drafts(self) -> List[str]:
        if not self.drafts_dir.is_dir():
            return []
        return sorted(p.name for p in self.drafts_dir.glob("*.md") if p.is_file())

    def read_draft(self, name: str) -> str:
        safe_name = _safe_md_name(name)
        path = self.drafts_dir / safe_name
        if not path.is_file():
            raise FileNotFoundError(f"Draft not found: {safe_name}")
        return path.read_text(encoding="utf-8", errors="replace")

    # -- Published (owner-confirmed, colleague-readable) --------------------
    def list_published(self) -> List[str]:
        if not self.published_dir.is_dir():
            return []
        return sorted(p.name for p in self.published_dir.glob("*.md") if p.is_file())

    def publish(
        self,
        draft_name: str,
        confirmed_by: str = "owner",
        privacy_rules: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """Owner confirmation gate: copy drafts/<name> to published/ and sign manifest."""
        safe_name = _safe_md_name(draft_name)
        draft_path = self.drafts_dir / safe_name
        if not draft_path.is_file():
            raise FileNotFoundError(f"Draft not found: {safe_name}")
        content = draft_path.read_text(encoding="utf-8", errors="replace")
        clean, _warnings = self.sanitize_public_text(content, privacy_rules)
        target = self.published_dir / safe_name
        target.write_text(clean, encoding="utf-8")
        self._register_published(
            safe_name,
            target,
            source="draft_confirm",
            confirmed_by=confirmed_by,
        )
        return target

    def write_public(
        self,
        name: str,
        content: str,
        source: str = "manual",
        confirmed_by: str = "owner",
        privacy_rules: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """Manually write/update a published public document with hard redaction + manifest."""
        safe_name = _safe_md_name(name)
        clean, _warnings = self.sanitize_public_text(content, privacy_rules)
        target = self.published_dir / safe_name
        target.write_text(clean if clean.endswith("\n") else clean + "\n", encoding="utf-8")
        self._register_published(
            safe_name,
            target,
            source=source,
            confirmed_by=confirmed_by,
        )
        return target

    def _register_published(
        self,
        name: str,
        path: Path,
        source: str,
        confirmed_by: str,
    ) -> None:
        data = self._load_manifest()
        digest = _sha256_bytes(path.read_bytes())
        data.setdefault("files", {})[name] = {
            "sha256": digest,
            "confirmed_at": _utc_now_iso(),
            "confirmed_by": confirmed_by,
            "source": source,
        }
        data["version"] = int(data.get("version") or 1)
        self._save_manifest(data)

    def revoke(self, name: str, confirmed_by: str = "owner") -> bool:
        """Immediately withdraw a published document from the colleague-visible area."""
        safe_name = _safe_md_name(name)
        removed = False
        target = self.published_dir / safe_name
        if target.exists() or target.is_symlink():
            try:
                target.unlink()
                removed = True
            except OSError:
                pass
        data = self._load_manifest()
        files = data.get("files")
        if isinstance(files, dict) and safe_name in files:
            files.pop(safe_name, None)
            data["files"] = files
            data["version"] = int(data.get("version") or 1)
            self._save_manifest(data)
            removed = True
        return removed

    def import_external_file(
        self,
        src_path: str | Path,
        target_name: Optional[str] = None,
        confirm: bool = False,
        privacy_rules: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """Import an external L1 redacted report; drafts by default, publish only when confirm=True."""
        src = Path(src_path).expanduser()
        if not src.is_file():
            raise FileNotFoundError(f"Source file not found: {src}")
        content = src.read_text(encoding="utf-8", errors="replace")
        name = target_name or src.name
        if confirm:
            return self.write_public(
                name,
                content,
                source="external_import",
                privacy_rules=privacy_rules,
            )
        return self.create_draft_from_markdown(name, content, privacy_rules=privacy_rules)


def _verified_published_files(sandbox_dir: Path) -> List[Path]:
    """Return published markdown files that are inside published/ and match manifest sha256."""
    published_dir = sandbox_dir / "published"
    if not published_dir.is_dir():
        return []
    try:
        published_root = published_dir.resolve(strict=True)
    except OSError:
        return []

    manifest_path = sandbox_dir / "manifest.json"
    files: Dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
                files = raw["files"]
        except Exception:
            files = {}

    verified: List[Tuple[float, Path]] = []
    for candidate in published_dir.glob("*.md"):
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        # Block symlink escapes outside published/ (e.g. -> main workspace or ~/.ssh).
        try:
            if not resolved.is_relative_to(published_root):
                continue
        except ValueError:
            continue
        if not resolved.is_file():
            continue
        entry = files.get(candidate.name)
        if not isinstance(entry, dict):
            continue
        expected = str(entry.get("sha256") or "").strip().lower()
        if not expected:
            continue
        try:
            data = resolved.read_bytes()
        except OSError:
            continue
        if _sha256_bytes(data) != expected:
            continue
        try:
            mtime = resolved.stat().st_mtime
        except OSError:
            continue
        verified.append((mtime, candidate))

    verified.sort(key=lambda pair: pair[0], reverse=True)
    return [p for _, p in verified]


def read_published_sandbox_context(
    sandbox_dir: Optional[str | Path] = None,
    max_chars: int = 4000,
) -> str:
    """Load only owner-confirmed & manifest-verified public sandbox markdown for colleagues."""
    if max_chars <= 0:
        return ""
    base = Path(sandbox_dir).expanduser() if sandbox_dir else default_sandbox_dir()
    verified_files = _verified_published_files(base)
    if not verified_files:
        return ""

    parts: List[str] = []
    for path in verified_files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            parts.append(f"## {path.name}\n{text}")
    if not parts:
        return ""

    combined = "\n\n---\n\n".join(parts)
    combined = redact_sensitive_text(redact_local_paths(combined))
    if len(combined) > max_chars:
        suffix = "\n...(truncated)"
        if max_chars <= len(suffix):
            combined = combined[:max_chars]
        else:
            combined = combined[: max_chars - len(suffix)].rstrip() + suffix
    return combined


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m daemon.public_sandbox",
        description="AgentHub 公开沙盒管理：草稿 → 本人确认 → 公开 → 可撤下",
    )
    parser.add_argument("--sandbox-dir", default=None, help="公开沙盒目录（默认 ~/.agenthub/public_sandbox）")
    parser.add_argument("--privacy-file", default=None, help="本地隐私规则文件（默认 ~/.agenthub/privacy.yaml）")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("init", help="初始化公开沙盒目录与 policy.md")
    sub.add_parser("list", help="列出待确认草稿与已公开文档")

    p_show = sub.add_parser("show-draft", help="查看草稿内容及硬规则扫描提示")
    p_show.add_argument("name")

    p_pub = sub.add_parser("publish", help="本人确认：将草稿发布到 published/ 并登记 manifest.json")
    p_pub.add_argument("name")

    p_write = sub.add_parser("write-public", help="本人直接写入/更新公开文档并登记 manifest.json")
    p_write.add_argument("--name", required=True)
    group = p_write.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", dest="file_path")
    group.add_argument("--text")

    p_revoke = sub.add_parser("revoke", help="立即从 published/ 撤下公开文档")
    p_revoke.add_argument("name")

    p_import = sub.add_parser("import", help="导入外部脱敏汇报（默认进 drafts/）")
    p_import.add_argument("src")
    p_import.add_argument("--name", default=None)
    p_import.add_argument("--confirm-publish", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    mgr = PublicSandboxManager(args.sandbox_dir, privacy_file=args.privacy_file)
    cmd = args.cmd or "list"

    if cmd == "init":
        print(f"已初始化公开沙盒: {mgr.sandbox_dir}")
        print(f"- 策展规则: {mgr.policy_path}")
        print(f"- 待审草稿: {mgr.drafts_dir} (仅主人可见)")
        print(f"- 已公开目录: {mgr.published_dir} (同事唯一可读)")
        return 0

    if cmd == "list":
        drafts = mgr.list_drafts()
        published = mgr.list_published()
        print(f"公开沙盒: {mgr.sandbox_dir}")
        print(f"\n待确认草稿 (drafts/, {len(drafts)}):")
        for name in drafts or []:
            print(f"  - {name}")
        if not drafts:
            print("  （无）")
        print(f"\n已公开内容 (published/, {len(published)}):")
        for name in published or []:
            print(f"  - {name}")
        if not published:
            print("  （无）")
        return 0

    if cmd == "show-draft":
        try:
            content = mgr.read_draft(args.name)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        rules = load_user_privacy_rules(args.privacy_file)
        warnings = scan_privacy_warnings(content, rules)
        if warnings:
            print("硬规则扫描提示:")
            for w in warnings:
                print(f"  ! {w}")
        else:
            print("硬规则扫描提示: 未命中硬阻断词/路径")
        print("\n--- 草稿内容 ---\n")
        print(content)
        return 0

    if cmd == "publish":
        try:
            target = mgr.publish(args.name)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已确认发布到公开沙盒: {target}")
        return 0

    if cmd == "write-public":
        if args.file_path:
            src = Path(args.file_path).expanduser()
            if not src.is_file():
                print(f"文件不存在: {src}", file=sys.stderr)
                return 1
            content = src.read_text(encoding="utf-8", errors="replace")
        else:
            content = args.text or ""
        target = mgr.write_public(args.name, content, source="manual")
        print(f"已写入公开文档并登记 manifest.json: {target}")
        return 0

    if cmd == "revoke":
        removed = mgr.revoke(args.name)
        if removed:
            print(f"已撤下公开文档: {args.name}")
            return 0
        print(f"未找到已公开文档: {args.name}", file=sys.stderr)
        return 1

    if cmd == "import":
        try:
            target = mgr.import_external_file(
                args.src,
                target_name=args.name,
                confirm=bool(args.confirm_publish),
            )
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.confirm_publish:
            print(f"已确认发布导入内容: {target}")
        else:
            print(f"已导入为待审草稿: {target}")
            print(f"审阅后可执行: python -m daemon.public_sandbox publish {target.name}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
