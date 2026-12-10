import type { Participant } from "../types";

export function escapeHtml(str: string): string {
  return String(str).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function escapeRegex(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function highlightMentions(html: string, participants: Participant[]): string {
  const sorted = [...participants].sort(
    (a, b) => (b.display_name || "").length - (a.display_name || "").length,
  );
  const tokens: Array<{ text: string; kind: "human" | "agent" }> = [];
  const seen = new Set<string>();
  for (const p of sorted) {
    for (const key of [p.display_name, p.handle]) {
      if (!key) continue;
      const low = key.toLowerCase();
      if (seen.has(low)) continue;
      seen.add(low);
      tokens.push({ text: escapeHtml(key), kind: p.kind });
    }
  }
  tokens.push({ text: "all", kind: "human" }, { text: "everyone", kind: "human" });
  const pattern = tokens.map((t) => escapeRegex(t.text)).join("|");
  if (!pattern) return html;
  const kindMap = new Map(tokens.map((t) => [t.text.toLowerCase(), t.kind]));
  const re = new RegExp(`@(${pattern})`, "gi");
  return html
    .split(/(<[^>]+>)/g)
    .map((part) => {
      if (part.startsWith("<")) return part;
      return part.replace(re, (_m, name: string) => {
        const cls = kindMap.get(name.toLowerCase()) === "human" ? "mention human-mention" : "mention";
        return `<span class="${cls}">@${name}</span>`;
      });
    })
    .join("");
}

function renderInlineMarkdown(raw: string, participants: Participant[]): string {
  const inlineCodes: string[] = [];
  const text = String(raw).replace(/`([^`\n]+)`/g, (_m, code: string) => {
    const idx = inlineCodes.length;
    inlineCodes.push(`<code>${escapeHtml(code)}</code>`);
    return `\u0000IC${idx}\u0000`;
  });

  let html = escapeHtml(text);
  html = html.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label: string, url: string) => {
    const safeUrl = url.replace(/"/g, "&quot;");
    return `<a href="${safeUrl}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });
  html = html.replace(/\*\*([^\n*]+?)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/__([^\n_]+?)__/g, "<strong>$1</strong>");
  html = html.replace(/~~([^\n~]+?)~~/g, "<del>$1</del>");
  html = html.replace(/(^|[^*\w])\*([^\s*][^\n*]*?[^\s*]|[^\s*])\*(?!\*)/g, "$1<em>$2</em>");
  html = highlightMentions(html, participants);
  html = html.replace(/\u0000IC(\d+)\u0000/g, (_m, idx: string) => inlineCodes[Number(idx)] || "");
  return html;
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((c) => c.trim());
}

export function formatContent(str: string, participants: Participant[]): string {
  const normalized = String(str || "").replace(/\r\n?/g, "\n");
  const codeBlocks: string[] = [];
  const withPlaceholders = normalized.replace(
    /```([^\n`]*)\n([\s\S]*?)```/g,
    (_m, lang: string, code: string) => {
      const idx = codeBlocks.length;
      const cleanLang = escapeHtml((lang || "").trim() || "code");
      const cleanCode = escapeHtml(code.replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="md-code-block"><div class="md-code-head"><span>${cleanLang}</span><button type="button" class="md-copy-btn">复制</button></div><pre><code>${cleanCode}</code></pre></div>`,
      );
      return `\n\u0000CB${idx}\u0000\n`;
    },
  );

  const lines = withPlaceholders.split("\n");
  const out: string[] = [];
  let i = 0;

  const isSpecialStart = (line: string, nextLine?: string): boolean => {
    const t = line.trim();
    if (!t) return true;
    if (/^\u0000CB\d+\u0000$/.test(t)) return true;
    if (/^#{1,4}\s+/.test(t)) return true;
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(t)) return true;
    if (/^>\s?/.test(t)) return true;
    if (/^[-*+]\s+/.test(t)) return true;
    if (/^\d+\.\s+/.test(t)) return true;
    if (
      t.includes("|") &&
      nextLine &&
      /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(nextLine)
    ) {
      return true;
    }
    return false;
  };

  while (i < lines.length) {
    const rawLine = lines[i];
    const trimmed = rawLine.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    const cbMatch = trimmed.match(/^\u0000CB(\d+)\u0000$/);
    if (cbMatch) {
      out.push(codeBlocks[Number(cbMatch[1])] || "");
      i++;
      continue;
    }

    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      out.push(`<h${level}>${renderInlineMarkdown(headingMatch[2], participants)}</h${level}>`);
      i++;
      continue;
    }

    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      out.push("<hr />");
      i++;
      continue;
    }

    if (
      trimmed.includes("|") &&
      i + 1 < lines.length &&
      /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[i + 1])
    ) {
      const headers = splitTableRow(rawLine);
      i += 2;
      const bodyRows: string[][] = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        bodyRows.push(splitTableRow(lines[i]));
        i++;
      }
      const thead = `<thead><tr>${headers.map((h) => `<th>${renderInlineMarkdown(h, participants)}</th>`).join("")}</tr></thead>`;
      const tbody = bodyRows.length
        ? `<tbody>${bodyRows.map((r) => `<tr>${headers.map((_h, ci) => `<td>${renderInlineMarkdown(r[ci] || "", participants)}</td>`).join("")}</tr>`).join("")}</tbody>`
        : "";
      out.push(`<div class="md-table-wrap"><table>${thead}${tbody}</table></div>`);
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      const quoteLines: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      out.push(
        `<blockquote>${quoteLines.map((l) => renderInlineMarkdown(l, participants)).join("<br>")}</blockquote>`,
      );
      continue;
    }

    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\s*[-*+]\s+/, ""), participants)}</li>`);
        i++;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ""), participants)}</li>`);
        i++;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    const paraLines = [rawLine];
    i++;
    while (i < lines.length && !isSpecialStart(lines[i], lines[i + 1])) {
      paraLines.push(lines[i]);
      i++;
    }
    out.push(`<p>${paraLines.map((l) => renderInlineMarkdown(l, participants)).join("<br>")}</p>`);
  }

  return out.join("");
}

export function fmtTime(ts: number): string {
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}
