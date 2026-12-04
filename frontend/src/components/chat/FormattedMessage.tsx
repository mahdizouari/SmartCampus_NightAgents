'use client';

import React from 'react';

interface FormattedMessageProps {
  content: string;
  isRtl?: boolean;
  onCitationClick?: (sourceNumber: number) => void;
}

const SOURCE_SPLIT_RE = /(\[Source\s+\d+\])/gi;
const INLINE_TOKEN_RE = /(\[Source\s+\d+\]|\*\*[^*]+\*\*|\*[^*]+\*)/gi;

function renderInlineSegments(
  text: string,
  onCitationClick?: (sourceNumber: number) => void,
): React.ReactNode[] {
  const parts = text.split(INLINE_TOKEN_RE);
  return parts.map((part, idx) => {
    if (!part) return null;

    if (/^\[Source\s+\d+\]$/i.test(part)) {
      const numMatch = part.match(/\d+/);
      const sourceNum = numMatch ? Number(numMatch[0]) : 1;
      return (
        <button
          key={idx}
          type="button"
          onClick={() => onCitationClick?.(sourceNum)}
          title={`Voir Source ${sourceNum}`}
          className="inline-flex items-center mx-0.5 px-1.5 py-0.5 rounded-md bg-blue-50 hover:bg-[#1D4ED8] text-[#1D4ED8] hover:text-white border border-blue-200/80 font-mono text-[11px] font-semibold transition-colors align-baseline"
        >
          Source {sourceNum}
        </button>
      );
    }

    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
      const inner = part.slice(2, -2);
      const subParts = inner.split(SOURCE_SPLIT_RE);
      return (
        <strong key={idx} className="font-bold text-[#0F172A]">
          {subParts.map((sp, sIdx) =>
            /^\[Source\s+\d+\]$/i.test(sp) ? (
              renderInlineSegments(sp, onCitationClick)
            ) : (
              <React.Fragment key={sIdx}>{sp}</React.Fragment>
            ),
          )}
        </strong>
      );
    }

    if (part.startsWith('*') && part.endsWith('*') && part.length > 2) {
      return (
        <em key={idx} className="italic text-slate-600">
          {part.slice(1, -1)}
        </em>
      );
    }

    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  return /^\|?(\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?$/.test(trimmed);
}

function parseTableRow(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((cell) => cell.trim());
}

function sanitizeVisionContent(raw: string): string {
  return raw
    // Strip leaked RAG chunk metadata tags: [École: IIT | Document: ... | Section: ...]
    .replace(/\[[^\]]*École\s*:[^\]]*\]/gi, '')
    // Remove dangling "Selon la source officielle (...) :" when nothing follows the colon
    .replace(/^Selon la source officielle\s*\([^)]+\)\s*:\s*$/gim, '')
    // Clean up extra horizontal spaces left behind
    .replace(/[ \t]{2,}/g, ' ')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

export const FormattedMessage: React.FC<FormattedMessageProps> = ({
  content,
  isRtl = false,
  onCitationClick,
}) => {
  const cleanedContent = sanitizeVisionContent(content);
  const lines = cleanedContent.split(/\r?\n/);
  const blocks: React.ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Markdown table block
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = parseTableRow(trimmed);
      i += 2; // skip header & separator
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim() !== '') {
        rows.push(parseTableRow(lines[i]));
        i += 1;
      }

      blocks.push(
        <div
          key={`tbl-${i}`}
          className="my-2 overflow-x-auto rounded-xl border border-slate-200/90 bg-white shadow-2xs"
        >
          <table className="w-full text-xs border-collapse">
            <thead>
              <tr className="bg-slate-50 border-b border-slate-200 text-[#0F2A5F]">
                {headers.map((h, hIdx) => (
                  <th
                    key={hIdx}
                    className={`py-2 px-3 font-bold ${isRtl ? 'text-right' : 'text-left'}`}
                  >
                    {renderInlineSegments(h, onCitationClick)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rows.map((row, rIdx) => (
                <tr key={rIdx} className="hover:bg-blue-50/30 transition-colors">
                  {headers.map((_, cIdx) => (
                    <td
                      key={cIdx}
                      className={`py-2 px-3 text-slate-700 ${isRtl ? 'text-right' : 'text-left'}`}
                    >
                      {renderInlineSegments(row[cIdx] || '', onCitationClick)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    // Headings (#, ##, ###, ####)
    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      blocks.push(
        <h4
          key={`hd-${i}`}
          className={`font-bold text-[#163F82] tracking-tight ${
            level === 1
              ? 'text-base pt-1 pb-1 border-b border-slate-100'
              : 'text-[15px] pt-1.5'
          }`}
        >
          {renderInlineSegments(headingMatch[2], onCitationClick)}
        </h4>,
      );
      i += 1;
      continue;
    }

    // Bullet list (- or * or •) in a structured editorial light card
    if (/^[-*•]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*•]\s+/, ''));
        i += 1;
      }
      blocks.push(
        <ul
          key={`ul-${i}`}
          className={`rounded-xl bg-slate-50/80 border border-slate-200/70 px-4 py-3 space-y-2 ${
            isRtl ? 'pr-7' : 'pl-7'
          } list-disc marker:text-[#1B4D9B]`}
        >
          {items.map((item, idx) => (
            <li key={idx} className="text-sm text-slate-800 leading-relaxed">
              {renderInlineSegments(item, onCitationClick)}
            </li>
          ))}
        </ul>,
      );
      continue;
    }

    // Numbered list (1. 2. ...) in a structured editorial light card
    if (/^\d+[.)]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+[.)]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+[.)]\s+/, ''));
        i += 1;
      }
      blocks.push(
        <ol
          key={`ol-${i}`}
          className={`rounded-xl bg-slate-50/80 border border-slate-200/70 px-4 py-3 space-y-2 ${
            isRtl ? 'pr-8' : 'pl-8'
          } list-decimal marker:font-bold marker:text-[#163F82]`}
        >
          {items.map((item, idx) => (
            <li key={idx} className="text-sm text-slate-800 leading-relaxed">
              {renderInlineSegments(item, onCitationClick)}
            </li>
          ))}
        </ol>,
      );
      continue;
    }

    // Regular paragraph
    blocks.push(
      <p
        key={`p-${i}`}
        className={`text-sm text-slate-800 whitespace-pre-wrap ${
          isRtl ? 'leading-[1.8]' : 'leading-relaxed'
        }`}
      >
        {renderInlineSegments(trimmed, onCitationClick)}
      </p>,
    );
    i += 1;
  }

  return (
    <div
      dir={isRtl ? 'rtl' : 'ltr'}
      className={`space-y-2.5 ${isRtl ? 'text-right' : 'text-left'}`}
    >
      {blocks}
    </div>
  );
};
