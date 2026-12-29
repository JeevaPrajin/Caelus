export type TableAlign = "left" | "center" | "right" | undefined;

export type MarkdownBlock =
  | { type: "heading"; level: number; text: string }
  | { type: "paragraph"; text: string }
  | { type: "ul"; items: string[] }
  | { type: "ol"; start: number; items: string[] }
  | { type: "blockquote"; text: string }
  | { type: "code"; lang: string; text: string }
  | { type: "table"; headers: string[]; aligns: TableAlign[]; rows: string[][] };

export type InlineToken =
  | { type: "text"; text: string }
  | { type: "bold"; text: string }
  | { type: "italic"; text: string }
  | { type: "strike"; text: string }
  | { type: "code"; text: string }
  | { type: "link"; text: string; href: string };

const SAFE_LINK_RE = /^https?:\/\/[^\s]+$/i;
const HEADING_RE = /^(#{1,6})\s+(.*)$/;
const UL_RE = /^\s*[-*+•]\s+(.*)$/;
const OL_RE = /^\s*(\d+)[.)]\s+(.*)$/;
const BQ_RE = /^\s*>\s?(.*)$/;
const FENCE_OPEN_RE = /^\s*```([a-zA-Z0-9_+-]*)\s*$/;
const FENCE_CLOSE_RE = /^\s*```\s*$/;
const HR_RE = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/;
const SEP_CELL_RE = /^:?-{2,}:?$/;

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
  const cells: string[] = [];
  let cur = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
      cur += "|";
      i += 1;
    } else if (trimmed[i] === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += trimmed[i];
    }
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableSeparator(line: string, expectedCols: number): TableAlign[] | null {
  if (!line.includes("|")) return null;
  const cells = splitTableRow(line);
  if (cells.length !== expectedCols || cells.length === 0) return null;
  const aligns: TableAlign[] = [];
  for (const c of cells) {
    if (!SEP_CELL_RE.test(c)) return null;
    const left = c.startsWith(":");
    const right = c.endsWith(":");
    if (left && right) aligns.push("center");
    else if (right) aligns.push("right");
    else if (left) aligns.push("left");
    else aligns.push(undefined);
  }
  return aligns;
}

function isTableStart(lines: string[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false;
  const headerLine = lines[idx];
  if (!headerLine.includes("|")) return false;
  const headers = splitTableRow(headerLine);
  if (headers.length === 0) return false;
  return parseTableSeparator(lines[idx + 1], headers.length) !== null;
}

/**
 * Removes a leading YAML frontmatter block (`--- ... ---`, Obsidian style)
 * so note previews never show raw metadata. Only a block at the very start
 * of the document with a closing delimiter is stripped; an unterminated
 * block or a `---` later in the text (e.g. a horizontal rule) is left alone.
 */
export function stripYamlFrontmatter(input: string): string {
  const text = (input || "").replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
  const lines = text.split("\n");
  if (lines[0]?.trim() !== "---") return text;
  for (let i = 1; i < lines.length; i += 1) {
    const marker = lines[i].trim();
    if (marker === "---" || marker === "...") {
      return lines.slice(i + 1).join("\n").replace(/^\n+/, "");
    }
  }
  return text;
}

/** Parses block-level Markdown into plain data objects without interpreting raw HTML. */
export function parseMarkdownBlocks(input: string): MarkdownBlock[] {
  const text = stripYamlFrontmatter(input || "");
  if (!text.trim()) return [];
  const lines = text.split("\n");
  const blocks: MarkdownBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    if (HR_RE.test(line)) {
      i += 1;
      continue;
    }

    const fence = FENCE_OPEN_RE.exec(line);
    if (fence) {
      const lang = fence[1] || "";
      const buf: string[] = [];
      i += 1;
      while (i < lines.length && !FENCE_CLOSE_RE.test(lines[i])) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      blocks.push({ type: "code", lang, text: buf.join("\n") });
      continue;
    }

    const heading = HEADING_RE.exec(line);
    if (heading) {
      blocks.push({ type: "heading", level: heading[1].length, text: heading[2].trim() });
      i += 1;
      continue;
    }

    if (isTableStart(lines, i)) {
      const headers = splitTableRow(lines[i]);
      const aligns = parseTableSeparator(lines[i + 1], headers.length) || headers.map(() => undefined);
      i += 2;
      const rows: string[][] = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        lines[i].includes("|") &&
        !FENCE_OPEN_RE.test(lines[i]) &&
        !HEADING_RE.test(lines[i]) &&
        !HR_RE.test(lines[i])
      ) {
        const rawCells = splitTableRow(lines[i]);
        const row = headers.map((_, colIdx) => rawCells[colIdx] ?? "");
        rows.push(row);
        i += 1;
      }
      blocks.push({ type: "table", headers, aligns, rows });
      continue;
    }

    const ulMatch = UL_RE.exec(line);
    if (ulMatch) {
      const items: string[] = [];
      while (i < lines.length) {
        const m = UL_RE.exec(lines[i]);
        if (!m) break;
        items.push(m[1].trim());
        i += 1;
      }
      blocks.push({ type: "ul", items });
      continue;
    }

    const olMatch = OL_RE.exec(line);
    if (olMatch) {
      const start = Math.max(1, Number.parseInt(olMatch[1], 10) || 1);
      const items: string[] = [];
      while (i < lines.length) {
        const m = OL_RE.exec(lines[i]);
        if (!m) break;
        items.push(m[2].trim());
        i += 1;
      }
      blocks.push({ type: "ol", start, items });
      continue;
    }

    const bqMatch = BQ_RE.exec(line);
    if (bqMatch) {
      const buf: string[] = [];
      while (i < lines.length) {
        const m = BQ_RE.exec(lines[i]);
        if (!m) break;
        buf.push(m[1]);
        i += 1;
      }
      blocks.push({ type: "blockquote", text: buf.join("\n") });
      continue;
    }

    const para: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !FENCE_OPEN_RE.test(lines[i]) &&
      !HEADING_RE.test(lines[i]) &&
      !isTableStart(lines, i) &&
      !UL_RE.test(lines[i]) &&
      !OL_RE.test(lines[i]) &&
      !BQ_RE.test(lines[i]) &&
      !HR_RE.test(lines[i])
    ) {
      para.push(lines[i]);
      i += 1;
    }
    blocks.push({ type: "paragraph", text: para.join("\n") });
  }

  return blocks;
}

const INLINE_RE =
  /(`[^`\n]+`)|(\*\*[^*\n]+\*\*|__[^_\n]+__)|(~~[^~\n]+~~)|(\*[^*\n]+\*)|(!?\[\[[^\]\n]+\]\])|(\[[^\]\n]+\]\([^)\s]+\))/g;

/** Parses inline Markdown tokens while leaving raw HTML and unsafe URLs as literal text. */
export function parseInlineTokens(text: string): InlineToken[] {
  const tokens: InlineToken[] = [];
  if (!text) return tokens;

  let lastIndex = 0;
  INLINE_RE.lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = INLINE_RE.exec(text)) !== null) {
    if (match.index > lastIndex) {
      tokens.push({ type: "text", text: text.slice(lastIndex, match.index) });
    }
    const raw = match[0];
    if (match[1]) {
      tokens.push({ type: "code", text: raw.slice(1, -1) });
    } else if (match[2]) {
      tokens.push({ type: "bold", text: raw.slice(2, -2) });
    } else if (match[3]) {
      tokens.push({ type: "strike", text: raw.slice(2, -2) });
    } else if (match[4]) {
      tokens.push({ type: "italic", text: raw.slice(1, -1) });
    } else if (match[5]) {
      // Obsidian wikilink/embed: [[Target|Alias]], [[Target#Heading]] -> display text only.
      const inner = raw.replace(/^!?\[\[/, "").replace(/\]\]$/, "");
      const [targetPart, alias] = inner.split("|", 2);
      const display = (alias || targetPart.split("#")[0]).trim();
      tokens.push({ type: "text", text: display });
    } else if (match[6]) {
      const sep = raw.indexOf("](");
      const label = raw.slice(1, sep);
      const href = raw.slice(sep + 2, -1);
      if (SAFE_LINK_RE.test(href)) {
        tokens.push({ type: "link", text: label, href });
      } else {
        tokens.push({ type: "text", text: raw });
      }
    }
    lastIndex = INLINE_RE.lastIndex;
  }

  if (lastIndex < text.length) {
    tokens.push({ type: "text", text: text.slice(lastIndex) });
  }
  return tokens;
}
