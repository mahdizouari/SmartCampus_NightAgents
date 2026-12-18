'use client';

import React, { useState, useEffect, useRef } from 'react';
import {
  Send,
  RefreshCw,
  RotateCcw,
  Volume2,
  CheckCircle2,
  Sparkles,
} from 'lucide-react';
import { useLanguage } from '@/lib/i18n';

interface VoiceNoteReviewCardProps {
  transcript: string;
  transcriptId: string;
  recordingSeconds?: number;
  audioUrl?: string | null;
  onConfirm: (finalTranscript: string) => void;
  onRetranscribe: () => void;
  onCancel: () => void;
  isTranscribing?: boolean;
  isProcessing?: boolean;
}

export const VoiceNoteReviewCard: React.FC<VoiceNoteReviewCardProps> = ({
  transcript,
  recordingSeconds,
  audioUrl,
  onConfirm,
  onRetranscribe,
  onCancel,
  isTranscribing = false,
  isProcessing = false,
}) => {
  const { t } = useLanguage();
  const [editedText, setEditedText] = useState(transcript);
  const [prevTranscript, setPrevTranscript] = useState(transcript);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // Sync editedText during render when new transcript arrives from re-transcription
  if (transcript !== prevTranscript) {
    setPrevTranscript(transcript);
    setEditedText(transcript);
  }

  // Auto-resize textarea to fit content without scrollbars
  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.max(80, textareaRef.current.scrollHeight)}px`;
    }
  }, [editedText]);

  return (
    <div className="max-w-3xl w-full mx-auto px-4 pb-2 animate-msg-enter">
      <div className="p-4 bg-white rounded-2xl border border-blue-200 shadow-md shadow-slate-900/5 space-y-3">
        {/* Header bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 pb-2.5 border-b border-slate-100">
          <div className="flex items-center gap-2.5">
            <div className="p-2 bg-[#0F2A5F] text-white rounded-xl shadow-xs">
              <Volume2 className="w-4 h-4" />
            </div>
            <div>
              <h4 className="text-xs font-bold text-[#0F172A] flex items-center gap-2">
                <span>{t.voiceReviewTitle}</span>
                <span className="px-2 py-0.5 text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200 rounded-full">
                  {t.voiceReviewBadge}
                </span>
              </h4>
              <p className="text-[11px] text-slate-500">
                {recordingSeconds ? t.voiceReviewAudioPrefix(recordingSeconds) : ''}
                {t.voiceReviewHint}
              </p>
            </div>
          </div>
        </div>

        {/* Audio Replay Bar */}
        {audioUrl && (
          <div className="pt-0.5">
            <audio
              controls
              preload="metadata"
              src={audioUrl}
              className="w-full h-9 rounded-lg"
            />
          </div>
        )}

        {/* Editable Textarea */}
        <div className="relative">
          <textarea
            ref={textareaRef}
            dir="auto"
            value={editedText}
            disabled={isTranscribing || isProcessing}
            onChange={(e) => setEditedText(e.target.value)}
            placeholder={t.voiceReviewPlaceholder}
            rows={2}
            className="w-full p-3 text-sm text-[#0F172A] bg-slate-50/70 border border-slate-200 rounded-xl focus:bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-[#1D4ED8] focus:outline-hidden transition-all leading-relaxed resize-none placeholder:text-slate-400"
          />
          {isTranscribing && (
            <div className="absolute inset-0 bg-white/85 backdrop-blur-xs flex items-center justify-center rounded-xl gap-2 text-xs font-semibold text-[#1D4ED8]">
              <RefreshCw className="w-4 h-4 animate-spin" />
              <span>{t.voiceTranscribingShort}</span>
            </div>
          )}
        </div>

        {/* Action Buttons */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <div className="flex items-center gap-1.5 text-[11px] text-slate-500">
            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
            <span>{t.voiceReviewControlNote}</span>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={isTranscribing || isProcessing}
              onClick={onCancel}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-slate-600 hover:text-red-600 hover:bg-red-50 border border-slate-200 rounded-xl transition-colors disabled:opacity-50"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              <span>{t.cancel}</span>
            </button>

            <button
              type="button"
              disabled={isTranscribing || isProcessing}
              onClick={onRetranscribe}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-[#1D4ED8] bg-blue-50 hover:bg-blue-100 border border-blue-200 rounded-xl transition-colors disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isTranscribing ? 'animate-spin' : ''}`} />
              <span>{t.voiceRetranscribeBtn}</span>
            </button>

            <button
              type="button"
              disabled={!editedText.trim() || isTranscribing || isProcessing}
              onClick={() => onConfirm(editedText.trim())}
              className="flex items-center gap-1.5 px-4 py-1.5 text-xs font-semibold text-white bg-[#0F2A5F] hover:bg-[#173B80] disabled:opacity-50 rounded-xl shadow-xs transition-all"
            >
              {isProcessing ? (
                <>
                  <Sparkles className="w-3.5 h-3.5 animate-spin" />
                  <span>{t.voiceSendingBtn}</span>
                </>
              ) : (
                <>
                  <Send className="w-3.5 h-3.5" />
                  <span>{t.voiceSendToVisionBtn}</span>
                </>
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
