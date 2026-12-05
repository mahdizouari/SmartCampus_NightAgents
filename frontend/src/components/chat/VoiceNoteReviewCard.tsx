'use client';

import React, { useState, useEffect, useRef } from 'react';
import {
  Send,
  RefreshCw,
  RotateCcw,
  Volume2,
  CheckCircle2,
  Globe,
  School,
  Sparkles,
} from 'lucide-react';
import { CampusScope, VoiceNoteMode } from '@/types';

interface VoiceNoteReviewCardProps {
  transcript: string;
  transcriptId: string;
  mode: VoiceNoteMode;
  campusScope: CampusScope;
  recordingSeconds?: number;
  onModeChange: (mode: VoiceNoteMode) => void;
  onCampusScopeChange: (scope: CampusScope) => void;
  onConfirm: (finalTranscript: string) => void;
  onRetranscribe: () => void;
  onCancel: () => void;
  isTranscribing?: boolean;
  isProcessing?: boolean;
}

export const VoiceNoteReviewCard: React.FC<VoiceNoteReviewCardProps> = ({
  transcript,
  mode,
  campusScope,
  recordingSeconds,
  onModeChange,
  onCampusScopeChange,
  onConfirm,
  onRetranscribe,
  onCancel,
  isTranscribing = false,
  isProcessing = false,
}) => {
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

  const modeLabels: Record<VoiceNoteMode, string> = {
    auto: 'Auto (FR/TN)',
    derja: 'Derja (تونسي)',
    ar: 'العربية (Fusha)',
    fr: 'Français',
  };

  const campusOptions: CampusScope[] = ['all', 'IIT', 'ISB', 'ISA'];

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
                <span>Vérification de votre note vocale</span>
                <span className="px-2 py-0.5 text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200 rounded-full">
                  Relecture requise
                </span>
              </h4>
              <p className="text-[11px] text-slate-500">
                {recordingSeconds ? `Audio (${recordingSeconds}s) · ` : ''}
                Relisez ou ajustez le texte avant l&apos;envoi à VISION.
              </p>
            </div>
          </div>

          {/* Campus Scope Selector */}
          <div className="flex items-center gap-1 bg-slate-100 p-0.5 rounded-xl text-xs">
            <School className="w-3.5 h-3.5 text-[#1D4ED8] ml-1.5 mr-0.5" />
            {campusOptions.map((scope) => (
              <button
                key={scope}
                type="button"
                onClick={() => onCampusScopeChange(scope)}
                className={`px-2 py-1 rounded-lg text-[11px] font-semibold transition-all ${
                  campusScope === scope
                    ? 'bg-white text-[#0F2A5F] shadow-xs'
                    : 'text-slate-600 hover:text-slate-900'
                }`}
              >
                {scope === 'all' ? 'Tous' : scope}
              </button>
            ))}
          </div>
        </div>

        {/* Language Mode Selector Bar */}
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-[11px] font-medium text-slate-600 flex items-center gap-1">
            <Globe className="w-3.5 h-3.5 text-[#1D4ED8]" />
            Langue Whisper :
          </span>
          <div className="flex flex-wrap gap-1">
            {(['auto', 'derja', 'ar', 'fr'] as VoiceNoteMode[]).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => onModeChange(m)}
                className={`px-2.5 py-1 rounded-lg text-[11px] font-semibold border transition-colors ${
                  mode === m
                    ? 'bg-blue-50 text-[#1D4ED8] border-blue-200'
                    : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
                }`}
              >
                {modeLabels[m]}
              </button>
            ))}
          </div>
        </div>

        {/* Editable Textarea */}
        <div className="relative">
          <textarea
            ref={textareaRef}
            dir="auto"
            value={editedText}
            disabled={isTranscribing || isProcessing}
            onChange={(e) => setEditedText(e.target.value)}
            placeholder="Transcription de votre message vocal (modifiable)..."
            rows={2}
            className="w-full p-3 text-sm text-[#0F172A] bg-slate-50/70 border border-slate-200 rounded-xl focus:bg-white focus:ring-2 focus:ring-blue-500/20 focus:border-[#1D4ED8] focus:outline-hidden transition-all leading-relaxed resize-none placeholder:text-slate-400"
          />
          {isTranscribing && (
            <div className="absolute inset-0 bg-white/85 backdrop-blur-xs flex items-center justify-center rounded-xl gap-2 text-xs font-semibold text-[#1D4ED8]">
              <RefreshCw className="w-4 h-4 animate-spin" />
              <span>Transcription en cours ({modeLabels[mode]})...</span>
            </div>
          )}
        </div>

        {/* Action Buttons */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <div className="flex items-center gap-1.5 text-[11px] text-slate-500">
            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
            <span>Vous gardez le contrôle avant envoi.</span>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={isTranscribing || isProcessing}
              onClick={onCancel}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-slate-600 hover:text-red-600 hover:bg-red-50 border border-slate-200 rounded-xl transition-colors disabled:opacity-50"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              <span>Annuler</span>
            </button>

            <button
              type="button"
              disabled={isTranscribing || isProcessing}
              onClick={onRetranscribe}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-[#1D4ED8] bg-blue-50 hover:bg-blue-100 border border-blue-200 rounded-xl transition-colors disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isTranscribing ? 'animate-spin' : ''}`} />
              <span>Re-transcrire</span>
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
                  <span>Envoi…</span>
                </>
              ) : (
                <>
                  <Send className="w-3.5 h-3.5" />
                  <span>Envoyer à VISION</span>
                </>
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
