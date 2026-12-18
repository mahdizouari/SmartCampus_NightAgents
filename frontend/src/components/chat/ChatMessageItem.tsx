'use client';

import React, { useState } from 'react';
import { ChatMessage, CragStatus, TrackRecommendation } from '@/types';
import {
  User,
  BookOpen,
  Volume2,
  ShieldAlert,
  ArrowRight,
  FileUp,
  Calendar,
  CheckCircle2,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  ShieldCheck,
} from 'lucide-react';
import { TrackCard } from './TrackCard';
import { VisionMascot } from './VisionMascot';
import { FormattedMessage } from './FormattedMessage';
import { useLanguage } from '@/lib/i18n';

interface ChatMessageItemProps {
  message: ChatMessage;
  senderLabel?: string;
  onActionTrigger?: (action: string) => void;
  onSelectTrack?: (track: TrackRecommendation) => void;
}

const CRAG_BADGE: Record<CragStatus, { label: string; classes: string }> = {
  GROUNDED: {
    label: 'Sources vérifiées',
    classes: 'bg-emerald-50 text-emerald-700 border-emerald-200/80',
  },
  LOW_CONFIDENCE: {
    label: 'À confirmer',
    classes: 'bg-amber-50 text-amber-700 border-amber-200/80',
  },
  NO_MATCH: {
    label: 'Info non disponible',
    classes: 'bg-slate-100 text-slate-600 border-slate-200',
  },
};

const SCHOOL_PILL: Record<string, string> = {
  IIT: 'bg-blue-50 text-[#1D4ED8] border-blue-200',
  ISB: 'bg-teal-50 text-[#0F766E] border-teal-200',
  ISA: 'bg-amber-50 text-[#D97706] border-amber-200',
};

/**
 * Strips redundant RAG chunk metadata headers ([École: ... | Section: ...])
 * and raw Markdown markers (#, **, >) so students & parents read clean prose.
 */
function cleanCitationSnippet(raw: string): string {
  return raw
    .replace(/^\s*\[[^\]]*École\s*:[^\]]*\]\s*/i, '')
    .replace(/#{1,6}\s*/g, '')
    .replace(/\*\*(.+?)\*\*/g, '$1')
    .replace(/(^|\s)>\s*/g, '$1')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

export const ChatMessageItem: React.FC<ChatMessageItemProps> = ({
  message,
  senderLabel = 'Vous',
  onActionTrigger,
  onSelectTrack,
}) => {
  const { t } = useLanguage();
  const [sourcesOpen, setSourcesOpen] = useState(false);

  const isVision = message.sender === 'vision';
  const summary = message.transcriptSummary;
  const isDefaultFrenchNoMatch =
    isVision &&
    message.cragStatus === 'NO_MATCH' &&
    /^Je ne dispose d['’]aucun passage officiel/i.test(message.content.trim());
  const displayContent = isDefaultFrenchNoMatch ? t.noMatchLocalizedReply : message.content;
  const arabicChars = (displayContent.match(/[\u0600-\u06FF]/g) || []).length;
  const latinChars = (displayContent.match(/[A-Za-z]/g) || []).length;
  const isRtlContent = arabicChars > 0 && arabicChars >= latinChars * 0.5;
  const cragBadge = message.cragStatus
    ? {
        ...CRAG_BADGE[message.cragStatus],
        label:
          message.cragStatus === 'GROUNDED'
            ? t.groundedBadge
            : message.cragStatus === 'LOW_CONFIDENCE'
            ? t.lowConfBadge
            : t.noMatchBadge,
      }
    : null;
  const citationCount = message.citations?.length ?? 0;

  if (!isVision) {
    return (
      <div className="flex w-full justify-end animate-msg-enter">
        <div className="flex flex-row-reverse items-start gap-2.5 max-w-[85%] sm:max-w-[75%]">
          <div className="w-8 h-8 rounded-full bg-[#1B4D9B] text-white flex items-center justify-center flex-shrink-0 shadow-xs mt-1">
            <User className="w-4 h-4" />
          </div>
          <div className="space-y-1">
            <div className="flex items-center justify-end gap-2 text-[11px] text-slate-500">
              <span className="font-semibold text-[#163F82]">{senderLabel}</span>
              <span>{message.timestamp}</span>
            </div>
            <div className="px-4 py-3 rounded-2xl rounded-tr-sm bg-[#1B4D9B] text-white text-sm leading-relaxed shadow-sm">
              {message.isVoice && (
                <div className="flex items-center gap-1.5 text-[11px] font-semibold mb-1 text-blue-100">
                  <Volume2 className="w-3.5 h-3.5" />
                  <span>{t.voiceNoteLabel}</span>
                </div>
              )}
              <p
                dir={isRtlContent ? 'rtl' : 'ltr'}
                className={`whitespace-pre-wrap ${
                  isRtlContent ? 'text-right leading-[1.7]' : 'text-left'
                }`}
              >
                {message.content}
              </p>
            </div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex w-full justify-start animate-msg-enter">
      <div className="flex items-start gap-3 w-full max-w-3xl">
        <VisionMascot state="idle" size="sm" interactive={false} className="mt-1 flex-shrink-0" />

        <div className="space-y-2.5 flex-1 min-w-0">
          {/* Clean minimalist header */}
          <div className="flex flex-wrap items-center gap-2 text-[11px]">
            <span className="font-bold text-[#163F82]">VISION</span>
            {cragBadge && (
              <span
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold border ${cragBadge.classes}`}
              >
                {message.cragStatus === 'GROUNDED' ? (
                  <ShieldCheck className="w-3 h-3" />
                ) : message.cragStatus === 'LOW_CONFIDENCE' ? (
                  <AlertTriangle className="w-3 h-3" />
                ) : (
                  <ShieldAlert className="w-3 h-3" />
                )}
                {cragBadge.label}
              </span>
            )}
            <span className="text-slate-500">{message.timestamp}</span>
            {message.modelUsed && (
              <span
                title={`Provider: ${message.provider || 'unknown'} | Model/Source: ${message.modelUsed}`}
                className={`px-2 py-0.5 rounded-full text-[10px] font-mono border ${
                  (message.provider === 'ollama' || message.provider === 'openai_compatible') &&
                  !message.modelUsed.includes('fallback') &&
                  !message.modelUsed.includes('guard') &&
                  !message.modelUsed.includes('deterministic') &&
                  !message.modelUsed.includes('sa79') &&
                  !message.modelUsed.includes('mock')
                    ? 'bg-indigo-50 text-indigo-700 border-indigo-200'
                    : 'bg-slate-100 text-slate-600 border-slate-200'
                }`}
              >
                {(message.provider === 'ollama' || message.provider === 'openai_compatible') &&
                !message.modelUsed.includes('fallback') &&
                !message.modelUsed.includes('guard') &&
                !message.modelUsed.includes('deterministic') &&
                !message.modelUsed.includes('sa79') &&
                !message.modelUsed.includes('mock')
                  ? `LLM · ${message.modelUsed}`
                  : `Template · ${message.modelUsed}`}
              </span>
            )}
            {message.dataSourcesUsed?.map((src) => {
              const isBdr = src === 'BDR_SQL';
              return (
                <span
                  key={src}
                  title={
                    isBdr
                      ? 'Données structurées PostgreSQL (BDR)'
                      : 'Documents officiels vectoriels (BDV pgvector)'
                  }
                  className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${
                    isBdr
                      ? 'bg-sky-50 text-sky-700 border-sky-200'
                      : 'bg-violet-50 text-violet-700 border-violet-200'
                  }`}
                >
                  {isBdr ? 'BDR · SQL' : src === 'BDV_RAG' ? 'BDV · RAG' : src}
                </span>
              );
            })}
          </div>

          {/* Editorial Light-Mode Bubble */}
          <div className="p-4 sm:p-5 rounded-2xl rounded-tl-sm bg-white border border-slate-200/85 text-[#0F172A] shadow-xs space-y-3">
            <FormattedMessage
              content={displayContent}
              isRtl={isRtlContent}
              onCitationClick={() => setSourcesOpen(true)}
            />

            {/* VLM Transcript Extraction Summary Card (VISION 1.4_Reader) */}
            {summary && (
              <div className="p-3.5 rounded-xl bg-slate-50/90 border border-slate-200 space-y-2.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-slate-200">
                  <div className="font-bold text-[#0F172A] flex items-center gap-1.5">
                    <CheckCircle2 className="w-4 h-4 text-emerald-600" />
                    <span>
                      Analyse du relevé (
                      {summary.document_type === 'RELEVE_BAC'
                        ? 'Baccalauréat'
                        : 'Relevé Universitaire'}
                      )
                    </span>
                  </div>
                  <span
                    className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${
                      summary.needs_manual_review || summary.discrepancy_detected
                        ? 'bg-amber-50 text-amber-800 border-amber-200'
                        : 'bg-emerald-50 text-emerald-800 border-emerald-200'
                    }`}
                  >
                    Confiance : {Math.round(summary.overall_confidence * 100)}%
                  </span>
                </div>

                <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 text-[11px]">
                  <div className="bg-white p-2 rounded-lg border border-slate-200/80">
                    <span className="text-slate-500 block">Niveau</span>
                    <span className="font-semibold text-[#0F172A]">
                      {summary.current_education_level || summary.diploma_stage}
                    </span>
                  </div>
                  <div className="bg-white p-2 rounded-lg border border-slate-200/80">
                    <span className="text-slate-500 block">Spécialité</span>
                    <span className="font-semibold text-[#0F172A]">
                      {summary.current_specialty || 'Non précisée'}
                    </span>
                  </div>
                  <div className="bg-white p-2 rounded-lg border border-slate-200/80">
                    <span className="text-slate-500 block">Moyenne retenue</span>
                    <span className="font-semibold text-[#1D4ED8]">
                      {summary.declared_overall_avg != null
                        ? `${summary.declared_overall_avg.toFixed(2)} / 20`
                        : 'À confirmer'}
                    </span>
                  </div>
                </div>

                {summary.grades.length > 0 && (
                  <div className="max-h-44 overflow-y-auto rounded-lg border border-slate-200 bg-white scrollbar-thin">
                    <table className="w-full text-left border-collapse text-[11px]">
                      <thead>
                        <tr className="bg-slate-50 text-slate-600 font-semibold border-b border-slate-200">
                          <th className="py-1.5 px-2.5">Matière</th>
                          <th className="py-1.5 px-2.5">Note</th>
                          <th className="py-1.5 px-2.5">Coef.</th>
                          <th className="py-1.5 px-2.5">Confiance</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {summary.grades.map((g, idx) => (
                          <tr
                            key={g.id || `${g.subject_name}-${idx}`}
                            className={g.needs_confirmation ? 'bg-amber-50/50' : ''}
                          >
                            <td className="py-1.5 px-2.5 font-medium text-slate-800">
                              {g.subject_name}
                            </td>
                            <td className="py-1.5 px-2.5 font-semibold text-[#0F172A]">
                              {g.grade_value}/{g.grade_scale}
                            </td>
                            <td className="py-1.5 px-2.5 text-slate-600">
                              {g.coefficient ?? '—'}
                            </td>
                            <td className="py-1.5 px-2.5">
                              {g.confidence_score != null ? (
                                <span
                                  className={`font-semibold ${
                                    g.needs_confirmation ? 'text-amber-700' : 'text-emerald-700'
                                  }`}
                                >
                                  {Math.round(g.confidence_score * 100)}%
                                  {g.needs_confirmation ? ' (à vérifier)' : ''}
                                </span>
                              ) : (
                                '—'
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                {(summary.needs_manual_review || summary.discrepancy_detected) && (
                  <div className="p-2.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-900 flex items-start gap-2 text-[11px]">
                    <AlertTriangle className="w-4 h-4 text-amber-600 flex-shrink-0 mt-0.5" />
                    <span>
                      Vérification humaine recommandée : certains champs ont une confiance &lt; 85%
                      ou un écart avec la moyenne déclarée.
                    </span>
                  </div>
                )}
              </div>
            )}

            {/* Collapsible Clean Citations Drawer-Strip */}
            {message.citations && citationCount > 0 && (
              <div className="pt-2 border-t border-slate-100">
                <button
                  type="button"
                  onClick={() => setSourcesOpen((prev) => !prev)}
                  className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-slate-50 hover:bg-blue-50 text-slate-700 hover:text-[#1D4ED8] border border-slate-200 hover:border-blue-200 text-[11px] font-semibold transition-colors"
                >
                  <BookOpen className="w-3.5 h-3.5 text-[#1D4ED8]" />
                  <span>{t.sourcesLabel(citationCount)}</span>
                  {sourcesOpen ? (
                    <ChevronUp className="w-3.5 h-3.5" />
                  ) : (
                    <ChevronDown className="w-3.5 h-3.5" />
                  )}
                </button>

                {sourcesOpen && (
                  <div className="mt-2.5 space-y-2 animate-msg-enter">
                    {message.citations.map((cite, idx) => {
                      const schoolUpper = cite.schoolCode?.toUpperCase();
                      const schoolClass =
                        (schoolUpper && SCHOOL_PILL[schoolUpper]) ||
                        'bg-slate-100 text-slate-700 border-slate-200';
                      return (
                        <div
                          key={`${cite.id || 'cite'}-${idx}`}
                          className="text-xs bg-slate-50/80 p-2.5 rounded-xl border border-slate-200/80 text-slate-600"
                        >
                          <div className="flex flex-wrap items-center gap-1.5 mb-1">
                            <span className="px-1.5 py-0.5 rounded-md bg-blue-50 text-[#1D4ED8] font-mono text-[10px] font-bold border border-blue-200/70">
                              Source {idx + 1}
                            </span>
                            {schoolUpper && (
                              <span
                                className={`px-1.5 py-0.5 rounded-full text-[10px] font-bold border ${schoolClass}`}
                              >
                                {schoolUpper}
                              </span>
                            )}
                            <span className="font-semibold text-[#0F172A]">
                              {cite.documentTitle}
                            </span>
                            {cite.section && (
                              <span className="text-slate-400">· {cite.section}</span>
                            )}
                          </div>
                          {cite.snippet && (
                            <p dir="auto" className="text-[11px] leading-relaxed text-slate-600 line-clamp-3">
                              {cleanCitationSnippet(cite.snippet)}
                            </p>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Recommendations list */}
          {message.recommendations && message.recommendations.length > 0 && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
              {message.recommendations.map((rec, idx) => (
                <TrackCard
                  key={`${rec.trackCode || 'track'}-${idx}`}
                  recommendation={rec}
                  onSelect={onSelectTrack}
                />
              ))}
            </div>
          )}

          {/* Action prompts (Give-or-Keep & Workflow CTAs) */}
          {message.actionPrompt === 'AUTH_REQUIRED' && (
            <div className="p-3 bg-amber-50/90 border border-amber-200 rounded-2xl flex flex-wrap items-center justify-between gap-3 text-xs">
              <div className="flex items-center gap-2 text-amber-900 font-medium">
                <ShieldAlert className="w-4 h-4 text-amber-600 flex-shrink-0" />
                <span>{t.ctaAuthText}</span>
              </div>
              <button
                type="button"
                onClick={() => onActionTrigger?.('AUTH_REQUIRED')}
                className="px-4 py-1.5 bg-[#E5AD06] hover:bg-[#D19B00] text-[#0F172A] font-bold rounded-full flex items-center gap-1.5 flex-shrink-0 shadow-xs transition-colors"
              >
                <span>{t.ctaAuthBtn}</span>
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {message.actionPrompt === 'CONFIRM_SHORTLIST' && (
            <div className="p-3.5 bg-[#EFF6FF]/90 border border-[#1B4D9B]/20 rounded-2xl flex flex-wrap items-center justify-between gap-3 text-xs">
              <span className="text-[#163F82] font-medium">{t.ctaShortlistText}</span>
              <button
                type="button"
                onClick={() => onActionTrigger?.('CONFIRM_SHORTLIST')}
                className="px-4 py-1.5 bg-[#1B4D9B] hover:bg-[#163F82] text-white font-semibold rounded-full flex items-center gap-1.5 flex-shrink-0 shadow-xs transition-colors"
              >
                <span>{t.ctaShortlistBtn}</span>
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {message.actionPrompt === 'UPLOAD_RELEVE' && (
            <div className="p-3.5 bg-emerald-50/80 border border-emerald-200 rounded-2xl flex flex-wrap items-center justify-between gap-3 text-xs">
              <div className="flex items-center gap-2 text-emerald-900 font-medium">
                <FileUp className="w-4 h-4 text-emerald-600 flex-shrink-0" />
                <span>{t.ctaUploadText}</span>
              </div>
              <button
                type="button"
                onClick={() => onActionTrigger?.('UPLOAD_RELEVE')}
                className="px-4 py-1.5 bg-[#0F766E] hover:bg-[#115E59] text-white font-semibold rounded-full flex items-center gap-1.5 flex-shrink-0 shadow-xs transition-colors"
              >
                <span>{t.ctaUploadBtn}</span>
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {message.actionPrompt === 'BOOK_SLOT' && (
            <div className="p-3.5 bg-[#EFF6FF]/90 border border-[#1B4D9B]/20 rounded-2xl flex flex-wrap items-center justify-between gap-3 text-xs">
              <div className="flex items-center gap-2 text-[#163F82] font-medium">
                <Calendar className="w-4 h-4 text-[#1B4D9B] flex-shrink-0" />
                <span>{t.ctaBookText}</span>
              </div>
              <button
                type="button"
                onClick={() => onActionTrigger?.('BOOK_SLOT')}
                className="px-4 py-1.5 bg-[#1B4D9B] hover:bg-[#163F82] text-white font-semibold rounded-full flex items-center gap-1.5 flex-shrink-0 shadow-xs transition-colors"
              >
                <span>{t.ctaBookBtn}</span>
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
