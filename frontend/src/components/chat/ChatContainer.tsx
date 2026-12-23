'use client';

import React, { useState, useRef, useEffect } from 'react';
import {
  Send,
  Mic,
  Paperclip,
  StopCircle,
  RotateCcw,
  X,
  AlertCircle,
  Sparkles,
  ClipboardCheck,
} from 'lucide-react';
import {
  CandidateStatus,
  ChatMessage,
  TrackRecommendation,
  UserSession,
} from '@/types';
import { chatService } from '@/services/chat-service';
import { documentService } from '@/services/document-service';
import { voiceNoteService } from '@/services/voice-note-service';
import { useLanguage } from '@/lib/i18n';
import { ChatMessageItem } from './ChatMessageItem';
import { StudentJourneyDrawer, StudentJourneyTab } from './StudentJourneyDrawer';
import { AuthTriggerReason } from '@/components/auth/AuthModal';
import { VoiceNoteReviewCard } from './VoiceNoteReviewCard';
import { VisionMascot, VisionMascotState } from './VisionMascot';

interface ChatContainerProps {
  session: UserSession;
  onOpenAuth: (reason?: AuthTriggerReason) => void;
  onTrackSelected?: (track: TrackRecommendation) => void;
  onStatusChange?: (status: CandidateStatus) => void;
  onNewChat?: () => void;
  resumeJourneyTab?: StudentJourneyTab | null;
  onResumeHandled?: () => void;
}

interface ReviewState {
  transcriptId: string;
  transcript: string;
  recordingSeconds: number;
}

let localMsgCounter = 0;
function nextLocalMsgId(prefix: string): string {
  localMsgCounter += 1;
  return `${prefix}-${localMsgCounter}`;
}

export const ChatContainer: React.FC<ChatContainerProps> = ({
  session,
  onOpenAuth,
  onTrackSelected,
  onStatusChange,
  onNewChat,
  resumeJourneyTab = null,
  onResumeHandled,
}) => {
  const { t } = useLanguage();
  const [messages, setMessages] = useState<ChatMessage[]>(() => chatService.getLocalHistory());
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [uploadingTranscript, setUploadingTranscript] = useState(false);

  // Voice note state
  const [isRecording, setIsRecording] = useState(false);
  const [recordingSeconds, setRecordingSeconds] = useState(0);
  const [recordedAudioBlob, setRecordedAudioBlob] = useState<Blob | null>(null);
  const [recordedAudioUrl, setRecordedAudioUrl] = useState<string | null>(null);
  const [micError, setMicError] = useState<string | null>(null);
  const [showSpeakingBurst, setShowSpeakingBurst] = useState(false);
  const [journeyTab, setJourneyTab] = useState<StudentJourneyTab | null>(null);

  // Voice note review state (Step 1 -> Step 2)
  const [reviewState, setReviewState] = useState<ReviewState | null>(null);
  const [isTranscribing, setIsTranscribing] = useState(false);

  const endOfChatRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const timerRef = useRef<NodeJS.Timeout | null>(null);
  const speakingTimerRef = useRef<NodeJS.Timeout | null>(null);
  const sendingRef = useRef<boolean>(false);
  const recordedAudioUrlRef = useRef<string | null>(null);
  const recordingSecondsRef = useRef<number>(0);
  const recordingCancelledRef = useRef<boolean>(false);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);
  const mediaStreamRef = useRef<MediaStream | null>(null);

  const hasConversation = messages.length > 0;
  const lastMsg = messages[messages.length - 1];

  const mascotState: VisionMascotState = isRecording
    ? 'listening'
    : sending || uploadingTranscript || isTranscribing
    ? 'thinking'
    : lastMsg?.sender === 'vision' && (lastMsg.recommendations?.length ?? 0) > 0
    ? 'celebrating'
    : showSpeakingBurst
    ? 'speaking'
    : 'idle';

  useEffect(() => {
    if (hasConversation) {
      endOfChatRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages.length, sending, uploadingTranscript, reviewState, isRecording, hasConversation]);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(140, Math.max(44, textareaRef.current.scrollHeight))}px`;
    }
  }, [input]);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearInterval(timerRef.current);
      if (speakingTimerRef.current) clearTimeout(speakingTimerRef.current);
      if (recordedAudioUrlRef.current) {
        URL.revokeObjectURL(recordedAudioUrlRef.current);
      }
      if (mediaStreamRef.current) {
        mediaStreamRef.current.getTracks().forEach((track) => track.stop());
      }
    };
  }, []);

  const replaceRecordedAudio = (blob: Blob | null) => {
    if (recordedAudioUrlRef.current) {
      URL.revokeObjectURL(recordedAudioUrlRef.current);
      recordedAudioUrlRef.current = null;
    }
    setRecordedAudioBlob(blob);
    if (blob) {
      const nextUrl = URL.createObjectURL(blob);
      recordedAudioUrlRef.current = nextUrl;
      setRecordedAudioUrl(nextUrl);
    } else {
      setRecordedAudioUrl(null);
    }
  };

  const triggerSpeakingPulse = () => {
    setShowSpeakingBurst(true);
    if (speakingTimerRef.current) clearTimeout(speakingTimerRef.current);
    speakingTimerRef.current = setTimeout(() => setShowSpeakingBurst(false), 2600);
  };

  const handleSend = async (customText?: string, isVoiceNote = false) => {
    const rawText = customText !== undefined ? customText : input;
    const textToSend = rawText.trim();
    if (sendingRef.current || (!textToSend && !isVoiceNote)) return;

    sendingRef.current = true;
    setInput('');
    setMicError(null);
    setSending(true);

    // Single source of truth: append user message ONCE in chatService & React state
    const userMsg = chatService.addUserMessage(textToSend, isVoiceNote);
    const streamMsgId = nextLocalMsgId('vis-stream');
    let streamBubbleInserted = false;
    setMessages((prev) => [...prev, userMsg]);

    try {
      const botReply = await chatService.sendMessageStream(
        {
          message: textToSend,
          isVoice: isVoiceNote,
          campus_scope: 'all',
        },
        {
          onToken: (delta) => {
            if (!streamBubbleInserted) {
              streamBubbleInserted = true;
              const placeholder: ChatMessage = {
                id: streamMsgId,
                sender: 'vision',
                content: delta,
                timestamp: new Date().toLocaleTimeString([], {
                  hour: '2-digit',
                  minute: '2-digit',
                }),
              };
              setMessages((prev) => [...prev, placeholder]);
            } else {
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === streamMsgId ? { ...m, content: `${m.content}${delta}` } : m,
                ),
              );
            }
          },
        },
        { skipAppendUser: true },
      );

      setMessages((prev) => {
        if (streamBubbleInserted) {
          return prev.map((m) => (m.id === streamMsgId ? botReply : m));
        }
        return [...prev, botReply];
      });
      triggerSpeakingPulse();
      if (botReply.candidateStatus) {
        onStatusChange?.(botReply.candidateStatus);
      }
      if (session.isAnonymous && botReply.actionPrompt === 'AUTH_REQUIRED') {
        onOpenAuth('AUTH_REQUIRED');
      }
    } catch (err: unknown) {
      setMicError(err instanceof Error ? err.message : t.sendError);
    } finally {
      sendingRef.current = false;
      setSending(false);
      window.requestAnimationFrame(() => textareaRef.current?.focus());
    }
  };

  useEffect(() => {
    if (!resumeJourneyTab || session.isAnonymous) return;
    const rafId = window.requestAnimationFrame(() => {
      setJourneyTab(resumeJourneyTab);
      onResumeHandled?.();
    });
    return () => window.cancelAnimationFrame(rafId);
  }, [resumeJourneyTab, session.isAnonymous, onResumeHandled]);

  const triggerTranscriptUploadPicker = () => {
    if (session.isAnonymous) {
      onOpenAuth('UPLOAD_RELEVE');
      return;
    }
    fileInputRef.current?.click();
  };

  const handleTranscriptFileSelected = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    if (session.isAnonymous) {
      onOpenAuth('UPLOAD_RELEVE');
      return;
    }

    const timeStr = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const uploadTurn: ChatMessage = {
      id: nextLocalMsgId('usr-doc'),
      sender: 'user',
      content: `${file.name}`,
      timestamp: timeStr,
    };
    chatService.appendMessage(uploadTurn);
    setMessages([...chatService.getLocalHistory()]);
    setUploadingTranscript(true);
    setMicError(null);

    try {
      const syncResult = await documentService.extractAndSyncTranscript(file);
      const readerMsg: ChatMessage = {
        id: nextLocalMsgId('vis-vlm'),
        sender: 'vision',
        subAgent: '1.4_Reader',
        actorStage: 'CANDIDATE',
        candidateStatus: 'AUTHENTICATED',
        content: syncResult.needs_manual_review
          ? t.transcriptNeedsReviewMsg(file.name, syncResult.grades_persisted_count)
          : t.transcriptSavedMsg(file.name, syncResult.grades_persisted_count),
        timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        transcriptSummary: syncResult,
      };
      chatService.appendMessage(readerMsg);
      setMessages([...chatService.getLocalHistory()]);
      triggerSpeakingPulse();
      onStatusChange?.('AUTHENTICATED');
    } catch (err: unknown) {
      const errText = err instanceof Error ? err.message : t.transcriptExtractError;
      setMicError(errText);
    } finally {
      setUploadingTranscript(false);
    }
  };

  const startVoiceRecording = async () => {
    setMicError(null);

    if (typeof window === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
      setMicError(t.micUnsupportedError);
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      mediaStreamRef.current = stream;

      let mimeType = '';
      if (typeof MediaRecorder !== 'undefined') {
        if (MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) {
          mimeType = 'audio/webm;codecs=opus';
        } else if (MediaRecorder.isTypeSupported('audio/webm')) {
          mimeType = 'audio/webm';
        } else if (MediaRecorder.isTypeSupported('audio/mp4')) {
          mimeType = 'audio/mp4';
        } else if (MediaRecorder.isTypeSupported('audio/ogg')) {
          mimeType = 'audio/ogg';
        }
      }

      const recorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream);

      mediaRecorderRef.current = recorder;
      audioChunksRef.current = [];

      recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) {
          audioChunksRef.current.push(event.data);
        }
      };

      recorder.onstop = async () => {
        if (recordingCancelledRef.current) {
          recordingCancelledRef.current = false;
          return;
        }
        const elapsedSeconds = recordingSecondsRef.current;
        const audioBlob = new Blob(audioChunksRef.current, {
          type: recorder.mimeType || 'audio/webm',
        });
        if (audioBlob.size < 256) {
          replaceRecordedAudio(null);
          setMicError(t.micTooShortError);
          return;
        }
        replaceRecordedAudio(audioBlob);
        await executeTranscription(audioBlob, elapsedSeconds);
      };

      recordingCancelledRef.current = false;
      recordingSecondsRef.current = 0;
      recorder.start(250);
      setIsRecording(true);
      setRecordingSeconds(0);

      timerRef.current = setInterval(() => {
        recordingSecondsRef.current += 1;
        setRecordingSeconds(recordingSecondsRef.current);
      }, 1000);
    } catch (err: unknown) {
      if (err instanceof Error) {
        if (err.name === 'NotAllowedError' || err.name === 'PermissionDeniedError') {
          setMicError(t.micPermissionDeniedError);
        } else if (err.name === 'NotFoundError') {
          setMicError(t.micNotFoundError);
        } else {
          setMicError(t.micGenericError(err.message));
        }
      } else {
        setMicError(t.micStartError);
      }
    }
  };

  const stopVoiceRecording = () => {
    if (timerRef.current) clearInterval(timerRef.current);
    setIsRecording(false);

    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.stop();
    }
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((track) => track.stop());
    }
  };

  const cancelVoiceRecording = () => {
    if (timerRef.current) clearInterval(timerRef.current);
    recordingCancelledRef.current = true;
    recordingSecondsRef.current = 0;
    setIsRecording(false);
    setRecordingSeconds(0);
    audioChunksRef.current = [];

    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.stop();
    }
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((track) => track.stop());
    }
  };

  const executeTranscription = async (blob: Blob, seconds: number) => {
    setIsTranscribing(true);
    setMicError(null);
    try {
      const res = await voiceNoteService.transcribe(blob, 'auto', 'all');
      setReviewState({
        transcriptId: res.transcript_id,
        transcript: res.transcript,
        recordingSeconds: seconds,
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : t.micTranscriptionError;
      setMicError(msg);
    } finally {
      setIsTranscribing(false);
    }
  };

  const handleRetranscribe = async () => {
    if (!recordedAudioBlob || !reviewState) return;
    await executeTranscription(recordedAudioBlob, reviewState.recordingSeconds);
  };

  const handleConfirmAndProcess = async (finalTranscript: string) => {
    const cleaned = finalTranscript.trim();
    if (!reviewState || !cleaned) return;

    // Close review card immediately and stream VISION dynamically inside the chat thread
    setReviewState(null);
    replaceRecordedAudio(null);
    await handleSend(cleaned, true);
  };

  const handleCancelReview = () => {
    setReviewState(null);
    replaceRecordedAudio(null);
  };

  const handleActionTrigger = (action: string) => {
    if (action === 'UPLOAD_RELEVE') {
      triggerTranscriptUploadPicker();
      return;
    }
    if (action === 'AUTH_REQUIRED' || action === 'CONFIRM_SHORTLIST' || action === 'BOOK_SLOT') {
      if (session.isAnonymous) {
        onOpenAuth(action);
      } else if (action === 'BOOK_SLOT') {
        setJourneyTab('rdv');
      } else {
        setJourneyTab('prefill');
      }
    }
  };

  const handleResetConversation = () => {
    if (onNewChat) {
      onNewChat();
    } else {
      chatService.startNewConversation();
      setMessages([...chatService.getLocalHistory()]);
    }
  };

  const senderLabel = session.isAnonymous
    ? t.visitorLabel
    : session.role === 'RESPONSABLE'
    ? session.school || 'NAU'
    : t.candidateLabel;

  return (
    <div className="flex flex-col flex-1 min-h-0 w-full">
      {/* Hidden file picker for VLM Transcript Extraction */}
      <input
        ref={fileInputRef}
        type="file"
        accept=".pdf,application/pdf,image/png,image/jpeg,image/webp"
        onChange={handleTranscriptFileSelected}
        className="hidden"
      />

      {/* Minimal Floating Top Action (only once a conversation starts) */}
      {hasConversation && (
        <div className="max-w-3xl w-full mx-auto px-4 pt-3 pb-1 flex items-center justify-between gap-2 flex-shrink-0">
          <div className="flex items-center gap-2 bg-white/85 backdrop-blur-sm px-2.5 py-1 rounded-full border border-white/80 shadow-2xs">
            <VisionMascot state={mascotState} size="sm" />
            <span className="text-xs font-bold text-[#163F82]">VISION</span>
          </div>
          <button
            type="button"
            onClick={handleResetConversation}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:text-[#163F82] bg-white/90 hover:bg-white border border-slate-200/90 hover:border-[#1B4D9B]/40 rounded-full shadow-2xs transition-colors"
          >
            <RotateCcw className="w-3.5 h-3.5" />
            <span>{t.newChat}</span>
          </button>
        </div>
      )}

      {/* Main Area over Live IIT Sfax Drone Video Background (zero scroll on Welcome view) */}
      <div
        className={`flex-1 px-4 ${
          hasConversation
            ? 'overflow-y-auto scrollbar-thin py-4'
            : 'overflow-hidden py-2 flex items-center justify-center'
        }`}
      >
        {!hasConversation ? (
          /* Clean Flagship Welcome Hero Floating Over Crystal-Sharp IIT Sfax Video */
          <div className="max-w-3xl w-full mx-auto flex flex-col items-center justify-center text-center space-y-4 animate-msg-enter">
            <VisionMascot state={mascotState} size="lg" />

            <div className="space-y-2.5 max-w-2xl w-full bg-white/88 backdrop-blur-md px-6 sm:px-8 py-4 sm:py-5 rounded-3xl border border-white/95 shadow-2xl shadow-[#0F2A5F]/15">
              <div className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-[#1B4D9B]/10 border border-[#E5AD06]/70 text-[11px] font-bold tracking-wide text-[#163F82]">
                <span className="w-1.5 h-1.5 rounded-full bg-[#E5AD06]" />
                <span>We inspire minds!</span>
              </div>
              <h1 className="text-xl sm:text-2xl lg:text-[26px] font-extrabold text-[#0F172A] tracking-tight sm:whitespace-nowrap">
                {t.welcomeGreeting}
              </h1>
              <p className="text-xs sm:text-sm text-slate-600 leading-relaxed max-w-xl mx-auto">
                {t.welcomeSubtitle}
              </p>
            </div>

            {/* 3 Crisp Starter Pills (FR / EN / AR) */}
            <div className="flex flex-wrap items-center justify-center gap-2 max-w-2xl">
              {t.starterPrompts.map((item) => (
                <button
                  key={item.label}
                  type="button"
                  onClick={() => void handleSend(item.prompt)}
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-full bg-white/94 hover:bg-white text-xs sm:text-sm font-semibold text-[#163F82] border border-white hover:border-[#E5AD06] shadow-md shadow-[#0F2A5F]/10 hover:shadow-lg hover:-translate-y-0.5 transition-all"
                >
                  <Sparkles className="w-3.5 h-3.5 text-[#E5AD06] flex-shrink-0" />
                  <span>{item.label}</span>
                </button>
              ))}
            </div>
          </div>
        ) : (
          /* Floating Frosted-White Editorial Chat Panel over Live IIT Video */
          <div className="max-w-3xl mx-auto bg-white/93 backdrop-blur-xl border border-white/90 rounded-3xl shadow-2xl shadow-[#0F2A5F]/15 px-4 sm:px-7 py-5 sm:py-6 space-y-5">
            {messages.map((m) => (
              <ChatMessageItem
                key={m.id}
                message={m}
                senderLabel={senderLabel}
                onActionTrigger={handleActionTrigger}
                onSelectTrack={onTrackSelected}
              />
            ))}

            {sending && (
              <div className="flex items-start gap-3 animate-msg-enter">
                <VisionMascot state="thinking" size="sm" interactive={false} />
                <div className="px-4 py-3 rounded-2xl rounded-tl-sm bg-white/95 backdrop-blur-sm border border-blue-200/80 shadow-xs flex items-center gap-2.5 text-xs font-medium text-[#163F82]">
                  <span className="flex gap-1">
                    <span className="w-1.5 h-1.5 rounded-full bg-[#1B4D9B] animate-bounce" />
                    <span
                      className="w-1.5 h-1.5 rounded-full bg-[#E5AD06] animate-bounce"
                      style={{ animationDelay: '0.15s' }}
                    />
                    <span
                      className="w-1.5 h-1.5 rounded-full bg-[#1B4D9B] animate-bounce"
                      style={{ animationDelay: '0.3s' }}
                    />
                  </span>
                  <span>{t.thinking}</span>
                </div>
              </div>
            )}

            {uploadingTranscript && (
              <div className="flex items-start gap-3 animate-msg-enter">
                <VisionMascot state="thinking" size="sm" interactive={false} />
                <div className="px-4 py-3 rounded-2xl rounded-tl-sm bg-emerald-50/95 border border-emerald-200 text-xs font-medium text-emerald-800">
                  {t.uploadingVlm}
                </div>
              </div>
            )}

            <div ref={endOfChatRef} />
          </div>
        )}
      </div>

      {/* Error Notification */}
      {micError && (
        <div className="max-w-3xl w-full mx-auto px-4 pb-2">
          <div className="p-3 bg-red-50/95 backdrop-blur-sm border border-red-200 rounded-2xl flex items-center justify-between text-xs text-red-700 shadow-xs">
            <div className="flex items-center gap-2">
              <AlertCircle className="w-4 h-4 text-red-600 flex-shrink-0" />
              <span>{micError}</span>
            </div>
            <button
              type="button"
              onClick={() => setMicError(null)}
              className="p-1 hover:bg-red-100 rounded-lg text-red-600"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* Voice Note Transcribing Progress Indicator (before review card renders) */}
      {isTranscribing && !reviewState && (
        <div className="max-w-3xl w-full mx-auto px-4 pb-2 animate-msg-enter">
          <div className="p-3 bg-blue-50/90 backdrop-blur-sm border border-blue-200 rounded-2xl flex items-center gap-2.5 text-xs font-semibold text-[#1D4ED8] shadow-xs">
            <Sparkles className="w-4 h-4 animate-spin flex-shrink-0" />
            <span>{t.voiceTranscribingBanner}</span>
          </div>
        </div>
      )}

      {/* Voice Note Step-2 Review Card */}
      {reviewState && (
        <VoiceNoteReviewCard
          transcript={reviewState.transcript}
          transcriptId={reviewState.transcriptId}
          recordingSeconds={reviewState.recordingSeconds}
          audioUrl={recordedAudioUrl}
          onConfirm={handleConfirmAndProcess}
          onRetranscribe={handleRetranscribe}
          onCancel={handleCancelReview}
          isTranscribing={isTranscribing}
          isProcessing={sending}
        />
      )}

      {/* ChatGPT-Inspired Clean Floating Composer */}
      <div className="px-4 pb-4 pt-1 flex-shrink-0">
        <div className="max-w-3xl mx-auto">
          {isRecording ? (
            <div className="flex flex-col sm:flex-row items-center justify-between gap-3 bg-white/95 backdrop-blur-md border-2 border-red-200 rounded-3xl px-5 py-3 text-red-700 shadow-xl shadow-red-500/10">
              <div className="flex items-center gap-3">
                <span className="w-3 h-3 rounded-full bg-red-600 animate-ping" />
                <div>
                  <span className="text-xs font-bold text-[#0F172A] block">
                    {t.recordingTitle} · {recordingSeconds}s
                  </span>
                  <span className="text-[11px] text-slate-500">{t.recordingHint}</span>
                </div>
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={cancelVoiceRecording}
                  className="px-3 py-1.5 text-xs text-slate-600 hover:bg-slate-100 rounded-xl font-semibold transition-colors"
                >
                  {t.cancel}
                </button>
                <button
                  type="button"
                  onClick={stopVoiceRecording}
                  className="flex items-center gap-1.5 px-3.5 py-1.5 bg-red-600 hover:bg-red-700 text-white rounded-xl text-xs font-bold shadow-xs transition-colors"
                >
                  <StopCircle className="w-4 h-4" />
                  <span>{t.transcribe}</span>
                </button>
              </div>
            </div>
          ) : (
            <div className="bg-white/95 backdrop-blur-md rounded-3xl border border-slate-200/90 focus-within:border-[#1B4D9B] focus-within:ring-4 focus-within:ring-[#1B4D9B]/15 shadow-xl shadow-[#163F82]/10 transition-all px-3 py-2 flex items-end gap-2">
              {/* Attach Transcript */}
              <button
                type="button"
                disabled={uploadingTranscript}
                onClick={triggerTranscriptUploadPicker}
                title={session.isAnonymous ? t.attachTooltipAnon : t.attachTooltip}
                className="p-2.5 text-slate-500 hover:text-[#1B4D9B] hover:bg-blue-50/80 rounded-full transition-colors disabled:opacity-40 flex-shrink-0"
              >
                <Paperclip className="w-4 h-4" />
              </button>

              {/* Sprint 2 Interactive Journey Drawer (VLM Prefill / QCM / RDV) */}
              <button
                type="button"
                onClick={() => setJourneyTab('prefill')}
                title={t.journeyBtnTooltip}
                className="hidden sm:inline-flex items-center gap-1 px-2.5 py-1.5 mb-1 text-[11px] font-semibold text-[#1B4D9B] bg-blue-50/80 hover:bg-blue-100 rounded-full transition-colors flex-shrink-0"
              >
                <ClipboardCheck className="w-3.5 h-3.5" />
                <span>{t.journeyBtnLabel}</span>
              </button>

              {/* Multiline Auto-Growing Textarea (Enter sends once, Shift+Enter newline) */}
              <textarea
                ref={textareaRef}
                value={input}
                dir="auto"
                rows={1}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (
                    e.key === 'Enter' &&
                    !e.shiftKey &&
                    !e.repeat &&
                    !e.nativeEvent.isComposing
                  ) {
                    e.preventDefault();
                    void handleSend();
                  }
                }}
                placeholder={session.isAnonymous ? t.inputPlaceholder : t.inputPlaceholderAuth}
                className="flex-1 py-2.5 px-1 text-sm text-[#0F172A] bg-transparent resize-none focus:outline-hidden placeholder:text-slate-400 leading-relaxed max-h-36"
              />

              {/* Voice Input */}
              <button
                type="button"
                onClick={startVoiceRecording}
                disabled={isTranscribing || sending}
                title={t.voiceTooltip}
                className="p-2.5 text-slate-500 hover:text-[#1B4D9B] hover:bg-blue-50/80 rounded-full transition-colors disabled:opacity-40 flex-shrink-0"
              >
                <Mic className="w-4 h-4" />
              </button>

              {/* Circular Send Button */}
              <button
                type="button"
                disabled={!input.trim() || sending}
                onClick={() => void handleSend()}
                aria-label={t.send}
                title={t.send}
                className="p-2.5 bg-[#1B4D9B] hover:bg-[#163F82] disabled:opacity-35 text-white rounded-full shadow-sm ring-2 ring-transparent hover:ring-[#E5AD06]/60 transition-all flex-shrink-0"
              >
                <Send className="w-4 h-4" />
              </button>
            </div>
          )}

          <p className="text-[10px] text-center text-slate-600 font-medium mt-2">
            {t.footerDisclaimer}
          </p>
        </div>
      </div>

      <StudentJourneyDrawer
        key={journeyTab || 'closed'}
        open={journeyTab !== null}
        initialTab={journeyTab || 'prefill'}
        isAnonymous={session.isAnonymous}
        onRequireAuth={() => {
          const reason: AuthTriggerReason =
            journeyTab === 'rdv' ? 'BOOK_SLOT' : 'PREINSCRIPTION';
          setJourneyTab(null);
          onOpenAuth(reason);
        }}
        onClose={() => setJourneyTab(null)}
      />
    </div>
  );
};
