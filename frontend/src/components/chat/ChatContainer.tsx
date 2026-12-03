'use client';

import React, { useState, useRef, useEffect } from 'react';
import Image from 'next/image';
import {
  Send,
  Mic,
  Paperclip,
  StopCircle,
  RotateCcw,
  X,
  AlertCircle,
  ArrowUpRight,
  Building2,
  Compass,
  Scale,
  GraduationCap,
} from 'lucide-react';
import {
  CampusScope,
  CandidateStatus,
  ChatMessage,
  TrackRecommendation,
  UserSession,
  VoiceNoteMode,
} from '@/types';
import { chatService } from '@/services/chat-service';
import { documentService } from '@/services/document-service';
import { voiceNoteService } from '@/services/voice-note-service';
import { ChatMessageItem } from './ChatMessageItem';
import { VoiceNoteReviewCard } from './VoiceNoteReviewCard';
import { VisionMascot, VisionMascotState } from './VisionMascot';

interface ChatContainerProps {
  session: UserSession;
  onOpenAuth: () => void;
  onTrackSelected?: (track: TrackRecommendation) => void;
  onStatusChange?: (status: CandidateStatus) => void;
  onNewChat?: () => void;
}

interface ReviewState {
  transcriptId: string;
  transcript: string;
  mode: VoiceNoteMode;
  campusScope: CampusScope;
  recordingSeconds: number;
}

const STARTER_CARDS: {
  title: string;
  subtitle: string;
  prompt: string;
  badge: string;
  badgeClass: string;
  icon: React.ComponentType<{ className?: string }>;
}[] = [
  {
    title: 'Formations Ingénieur & Licences IIT',
    subtitle: 'Découvrir les spécialités, cycles et débouchés',
    prompt: 'Quelles sont les filières d’ingénieur et licences à l’IIT ?',
    badge: 'IIT',
    badgeClass: 'bg-blue-50 text-[#1D4ED8] border-blue-200',
    icon: GraduationCap,
  },
  {
    title: 'Comparer Prépa vs Licence',
    subtitle: 'Différence de parcours et passerelles possibles',
    prompt: 'Compare Prépa vs Licence à l’IIT pour un bachelier scientifique.',
    badge: 'Comparatif',
    badgeClass: 'bg-slate-100 text-[#0F2A5F] border-slate-200',
    icon: Scale,
  },
  {
    title: 'Programmes Business ISB',
    subtitle: 'Management, finance, marketing et business',
    prompt: 'Quelles sont les licences disponibles à l’ISB ?',
    badge: 'ISB',
    badgeClass: 'bg-teal-50 text-[#0F766E] border-teal-200',
    icon: Building2,
  },
  {
    title: 'Orientation en Derja / Arabizi',
    subtitle: '3aslema! Nheb na3ref kifech nsajel fi NAU',
    prompt: '3aslema! Nheb na3ref kifech nsajel fi l’IIT wala l’ISB',
    badge: 'Derja · تونسي',
    badgeClass: 'bg-amber-50 text-[#D97706] border-amber-200',
    icon: Compass,
  },
];

export const ChatContainer: React.FC<ChatContainerProps> = ({
  session,
  onOpenAuth,
  onTrackSelected,
  onStatusChange,
  onNewChat,
}) => {
  const [messages, setMessages] = useState<ChatMessage[]>(() => chatService.getLocalHistory());
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [uploadingTranscript, setUploadingTranscript] = useState(false);

  // Voice note recording state
  const [isRecording, setIsRecording] = useState(false);
  const [recordingSeconds, setRecordingSeconds] = useState(0);
  const [voiceMode, setVoiceMode] = useState<VoiceNoteMode>('auto');
  const [campusScope, setCampusScope] = useState<CampusScope>('all');
  const [recordedAudioBlob, setRecordedAudioBlob] = useState<Blob | null>(null);
  const [micError, setMicError] = useState<string | null>(null);
  const [showSpeakingBurst, setShowSpeakingBurst] = useState(false);

  // Voice note review state (Step 1 -> Step 2)
  const [reviewState, setReviewState] = useState<ReviewState | null>(null);
  const [isTranscribing, setIsTranscribing] = useState(false);
  const [isProcessingVoice, setIsProcessingVoice] = useState(false);

  const endOfChatRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const timerRef = useRef<NodeJS.Timeout | null>(null);
  const speakingTimerRef = useRef<NodeJS.Timeout | null>(null);
  const recordingSecondsRef = useRef<number>(0);
  const recordingCancelledRef = useRef<boolean>(false);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);
  const mediaStreamRef = useRef<MediaStream | null>(null);

  const hasUserMessages = messages.some((m) => m.sender === 'user');
  const lastMsg = messages[messages.length - 1];

  const mascotState: VisionMascotState = isRecording
    ? 'listening'
    : sending || uploadingTranscript || isTranscribing || isProcessingVoice
    ? 'thinking'
    : lastMsg?.sender === 'vision' && (lastMsg.recommendations?.length ?? 0) > 0
    ? 'celebrating'
    : showSpeakingBurst
    ? 'speaking'
    : 'idle';

  useEffect(() => {
    if (hasUserMessages) {
      endOfChatRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages, sending, uploadingTranscript, reviewState, isRecording, hasUserMessages]);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(132, Math.max(40, textareaRef.current.scrollHeight))}px`;
    }
  }, [input]);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearInterval(timerRef.current);
      if (speakingTimerRef.current) clearTimeout(speakingTimerRef.current);
      if (mediaStreamRef.current) {
        mediaStreamRef.current.getTracks().forEach((track) => track.stop());
      }
    };
  }, []);

  const triggerSpeakingPulse = () => {
    setShowSpeakingBurst(true);
    if (speakingTimerRef.current) clearTimeout(speakingTimerRef.current);
    speakingTimerRef.current = setTimeout(() => setShowSpeakingBurst(false), 2600);
  };

  const handleSend = async (customText?: string, isVoiceNote = false) => {
    const textToSend = customText || input;
    if (!textToSend.trim() && !isVoiceNote) return;

    setInput('');
    setSending(true);

    try {
      const botReply = await chatService.sendMessage({
        message: textToSend,
        isVoice: isVoiceNote,
        campus_scope: campusScope,
      });
      setMessages([...chatService.getLocalHistory()]);
      triggerSpeakingPulse();
      if (botReply.candidateStatus) {
        onStatusChange?.(botReply.candidateStatus);
      }
    } finally {
      setSending(false);
    }
  };

  const triggerTranscriptUploadPicker = () => {
    if (session.isAnonymous) {
      onOpenAuth();
      return;
    }
    fileInputRef.current?.click();
  };

  const handleTranscriptFileSelected = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    if (session.isAnonymous) {
      onOpenAuth();
      return;
    }

    const timeStr = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const uploadTurn: ChatMessage = {
      id: `usr-doc-${Date.now()}`,
      sender: 'user',
      content: `Dépôt du relevé officiel pour extraction VLM : ${file.name}`,
      timestamp: timeStr,
    };
    chatService.appendMessage(uploadTurn);
    setMessages([...chatService.getLocalHistory()]);
    setUploadingTranscript(true);
    setMicError(null);

    try {
      const syncResult = await documentService.extractAndSyncTranscript(file);
      const readerMsg: ChatMessage = {
        id: `vis-vlm-${Date.now()}`,
        sender: 'vision',
        subAgent: '1.4_Reader',
        actorStage: 'CANDIDATE',
        candidateStatus: 'AUTHENTICATED',
        content: syncResult.needs_manual_review
          ? `J’ai analysé votre relevé (${file.name}) et pré-rempli votre profil Candidat (${syncResult.grades_persisted_count} matières détectées). Vérifiez les champs signalés avant validation finale.`
          : `Votre relevé officiel (${file.name}) a été extrait et synchronisé dans votre dossier Candidat (${syncResult.grades_persisted_count} matières enregistrées).`,
        timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        transcriptSummary: syncResult,
      };
      chatService.appendMessage(readerMsg);
      setMessages([...chatService.getLocalHistory()]);
      triggerSpeakingPulse();
      onStatusChange?.('AUTHENTICATED');
    } catch (err: unknown) {
      const errText =
        err instanceof Error
          ? err.message
          : 'Impossible d’extraire le relevé officiel (vérifiez votre connexion Candidat ou le format PDF/PNG/JPG).';
      setMicError(errText);
    } finally {
      setUploadingTranscript(false);
    }
  };

  const startVoiceRecording = async () => {
    setMicError(null);

    if (typeof window === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
      setMicError('L’enregistrement audio n’est pas supporté sur ce navigateur.');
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
        setRecordedAudioBlob(audioBlob);
        await executeTranscription(audioBlob, voiceMode, campusScope, elapsedSeconds);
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
          setMicError(
            'Accès au microphone refusé. Autorisez le microphone dans votre navigateur.',
          );
        } else if (err.name === 'NotFoundError') {
          setMicError('Aucun microphone détecté sur cet appareil.');
        } else {
          setMicError(`Erreur microphone : ${err.message}`);
        }
      } else {
        setMicError('Impossible de démarrer l’enregistrement audio.');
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

  const executeTranscription = async (
    blob: Blob,
    mode: VoiceNoteMode,
    scope: CampusScope,
    seconds: number,
  ) => {
    setIsTranscribing(true);
    setMicError(null);
    try {
      const res = await voiceNoteService.transcribe(blob, mode, scope);
      setReviewState({
        transcriptId: res.transcript_id,
        transcript: res.transcript,
        mode: res.mode,
        campusScope: res.campus_scope,
        recordingSeconds: seconds,
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'Erreur de transcription Whisper.';
      setMicError(msg);
    } finally {
      setIsTranscribing(false);
    }
  };

  const handleRetranscribe = async () => {
    if (!recordedAudioBlob || !reviewState) return;
    await executeTranscription(
      recordedAudioBlob,
      reviewState.mode,
      reviewState.campusScope,
      reviewState.recordingSeconds,
    );
  };

  const handleConfirmAndProcess = async (finalTranscript: string) => {
    if (!reviewState || !finalTranscript.trim()) return;

    setIsProcessingVoice(true);
    try {
      const botMsg = await voiceNoteService.process({
        transcript_id: reviewState.transcriptId,
        final_transcript: finalTranscript,
        campus_scope: reviewState.campusScope,
        mode: reviewState.mode,
      });
      setMessages([...chatService.getLocalHistory()]);
      triggerSpeakingPulse();
      if (botMsg.candidateStatus) {
        onStatusChange?.(botMsg.candidateStatus);
      }
      setReviewState(null);
      setRecordedAudioBlob(null);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'Erreur de traitement vocal.';
      setMicError(msg);
    } finally {
      setIsProcessingVoice(false);
    }
  };

  const handleCancelReview = () => {
    setReviewState(null);
    setRecordedAudioBlob(null);
  };

  const handleActionTrigger = (action: string) => {
    if (action === 'UPLOAD_RELEVE') {
      triggerTranscriptUploadPicker();
      return;
    }
    if (action === 'AUTH_REQUIRED' || action === 'CONFIRM_SHORTLIST' || action === 'BOOK_SLOT') {
      if (session.isAnonymous) {
        onOpenAuth();
      } else if (action === 'BOOK_SLOT') {
        void handleSend('Je souhaite consulter les créneaux d’entretien disponibles.');
      } else {
        void handleSend('Je confirme ma sélection de filières pour mon dossier Candidat.');
      }
    }
  };

  const handleResetConversation = () => {
    if (onNewChat) {
      onNewChat();
    } else {
      chatService.resetHistory();
      setMessages([...chatService.getLocalHistory()]);
    }
  };

  const senderLabel = session.isAnonymous
    ? 'Visiteur'
    : session.role === 'RESPONSABLE'
    ? `Resp. ${session.school || 'NAU'}`
    : 'Candidat';

  const campusPillClass = (scope: CampusScope, active: boolean) => {
    if (!active) return 'text-slate-600 hover:text-[#0F172A] hover:bg-white/70';
    if (scope === 'IIT') return 'bg-[#1D4ED8] text-white shadow-xs';
    if (scope === 'ISB') return 'bg-[#0F766E] text-white shadow-xs';
    if (scope === 'ISA') return 'bg-[#D97706] text-white shadow-xs';
    return 'bg-[#0F2A5F] text-white shadow-xs';
  };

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

      {/* Active thread mini status strip (only when conversation has started) */}
      {hasUserMessages && (
        <div className="max-w-3xl w-full mx-auto px-4 pt-3 pb-1 flex items-center justify-between gap-2 flex-shrink-0">
          <div className="flex items-center gap-2.5">
            <VisionMascot state={mascotState} size="sm" />
            <div className="leading-tight">
              <div className="text-xs font-bold text-[#0F2A5F] flex items-center gap-1.5">
                <span>Assistant VISION</span>
                <span className="text-[10px] font-medium text-slate-400">·</span>
                <span className="text-[11px] font-medium text-emerald-700">
                  {mascotState === 'thinking'
                    ? 'Recherche catalogue & corpus…'
                    : mascotState === 'listening'
                    ? 'Écoute en cours…'
                    : 'En ligne'}
                </span>
              </div>
            </div>
          </div>

          <button
            type="button"
            onClick={handleResetConversation}
            className="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-semibold text-slate-600 hover:text-[#0F2A5F] bg-white hover:bg-slate-50 border border-slate-200 rounded-xl transition-colors shadow-2xs"
          >
            <RotateCcw className="w-3.5 h-3.5" />
            <span>Nouvelle discussion</span>
          </button>
        </div>
      )}

      {/* Main Scrollable Canvas */}
      <div className="flex-1 overflow-y-auto scrollbar-thin px-4 py-4">
        {!hasUserMessages ? (
          /* Clean, Airy Light-Mode Welcome Canvas */
          <div className="max-w-3xl mx-auto min-h-full flex flex-col justify-center py-2 sm:py-6 space-y-6 animate-msg-enter">
            {/* Hero Visual Card with 3D Campus + Interactive 3D VISION Robot */}
            <div className="relative rounded-3xl bg-white border border-slate-200/90 shadow-sm overflow-hidden p-5 sm:p-7">
              {/* Soft Studio 3D Campus Backdrop on Desktop */}
              <div className="hidden md:block absolute right-0 top-0 bottom-0 w-72 pointer-events-none opacity-85">
                <Image
                  src="/images/campus-hero-3d.jpg"
                  alt="SmartCampus NAU 3D Pavilion"
                  fill
                  sizes="288px"
                  className="object-cover object-center"
                  priority
                />
                <div className="absolute inset-0 bg-gradient-to-r from-white via-white/75 to-transparent" />
              </div>

              <div className="relative z-10 flex flex-col sm:flex-row items-center sm:items-start gap-5 max-w-xl">
                <VisionMascot state={mascotState} size="lg" className="flex-shrink-0" />

                <div className="text-center sm:text-left space-y-2.5">
                  <div className="inline-flex flex-wrap items-center justify-center sm:justify-start gap-1.5">
                    <span className="px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-blue-50 text-[#1D4ED8] border border-blue-200/80">
                      IIT · Ingénierie
                    </span>
                    <span className="px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-teal-50 text-[#0F766E] border border-teal-200/80">
                      ISB · Business
                    </span>
                    <span className="px-2.5 py-0.5 rounded-full text-[11px] font-bold bg-amber-50 text-[#D97706] border border-amber-200/80">
                      ISA · Architecture
                    </span>
                  </div>

                  <h1 className="text-xl sm:text-2xl font-extrabold text-[#0F172A] tracking-tight">
                    Bonjour, je suis VISION
                  </h1>

                  <p className="text-xs sm:text-sm text-slate-600 leading-relaxed">
                    Posez vos questions librement en <strong>Français</strong>,{' '}
                    <strong>العربية</strong>, <strong>Derja</strong> ou <strong>Arabizi</strong> sur
                    les filières, prérequis et tarifs publiés du groupe NAU.
                  </p>
                </div>
              </div>
            </div>

            {/* 2x2 Interactive Starter Prompt Cards */}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              {STARTER_CARDS.map((card) => {
                const Icon = card.icon;
                return (
                  <button
                    key={card.title}
                    type="button"
                    onClick={() => void handleSend(card.prompt)}
                    className="group text-left p-4 rounded-2xl bg-white border border-slate-200/90 hover:border-blue-300 hover:shadow-md hover:-translate-y-0.5 transition-all duration-200 flex items-start justify-between gap-3"
                  >
                    <div className="space-y-1.5 min-w-0">
                      <div className="flex items-center gap-2">
                        <span
                          className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${card.badgeClass}`}
                        >
                          {card.badge}
                        </span>
                      </div>
                      <h3 className="text-xs sm:text-sm font-bold text-[#0F172A] group-hover:text-[#1D4ED8] transition-colors truncate">
                        {card.title}
                      </h3>
                      <p className="text-[11px] text-slate-500 line-clamp-1">{card.subtitle}</p>
                    </div>
                    <div className="w-8 h-8 rounded-xl bg-slate-50 group-hover:bg-blue-50 border border-slate-200/80 group-hover:border-blue-200 flex items-center justify-center flex-shrink-0 transition-colors">
                      <Icon className="w-4 h-4 text-slate-500 group-hover:text-[#1D4ED8] transition-colors" />
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        ) : (
          /* Message Stream */
          <div className="max-w-3xl mx-auto space-y-5 pb-4">
            {messages
              .filter((m) => !(m.id === 'msg-welcome' && m.sender === 'vision'))
              .map((m) => (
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
                <div className="px-4 py-3 rounded-2xl rounded-tl-sm bg-white border border-blue-200/80 shadow-xs flex items-center gap-2.5 text-xs font-medium text-[#0F2A5F]">
                  <span className="flex gap-1">
                    <span className="w-1.5 h-1.5 rounded-full bg-[#1D4ED8] animate-bounce" />
                    <span
                      className="w-1.5 h-1.5 rounded-full bg-[#1D4ED8] animate-bounce"
                      style={{ animationDelay: '0.15s' }}
                    />
                    <span
                      className="w-1.5 h-1.5 rounded-full bg-[#1D4ED8] animate-bounce"
                      style={{ animationDelay: '0.3s' }}
                    />
                  </span>
                  <span>VISION consulte le catalogue et les sources officielles…</span>
                </div>
              </div>
            )}

            {uploadingTranscript && (
              <div className="flex items-start gap-3 animate-msg-enter">
                <VisionMascot state="thinking" size="sm" interactive={false} />
                <div className="px-4 py-3 rounded-2xl rounded-tl-sm bg-emerald-50/80 border border-emerald-200 text-xs font-medium text-emerald-800">
                  Analyse visuelle (VLM) du relevé officiel en cours…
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
          <div className="p-3 bg-red-50 border border-red-200 rounded-2xl flex items-center justify-between text-xs text-red-700 shadow-xs">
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

      {/* Voice Note Step-2 Review Card */}
      {reviewState && (
        <VoiceNoteReviewCard
          transcript={reviewState.transcript}
          transcriptId={reviewState.transcriptId}
          mode={reviewState.mode}
          campusScope={reviewState.campusScope}
          recordingSeconds={reviewState.recordingSeconds}
          onModeChange={(newMode) =>
            setReviewState((prev) => (prev ? { ...prev, mode: newMode } : null))
          }
          onCampusScopeChange={(newScope) =>
            setReviewState((prev) => (prev ? { ...prev, campusScope: newScope } : null))
          }
          onConfirm={handleConfirmAndProcess}
          onRetranscribe={handleRetranscribe}
          onCancel={handleCancelReview}
          isTranscribing={isTranscribing}
          isProcessing={isProcessingVoice}
        />
      )}

      {/* Sticky Floating Light Composer */}
      <div className="px-4 pb-4 pt-1 flex-shrink-0 bg-gradient-to-t from-[#F8FAFC] via-[#F8FAFC]/95 to-transparent">
        <div className="max-w-3xl mx-auto">
          {isRecording ? (
            <div className="flex flex-col sm:flex-row items-center justify-between gap-3 bg-white border-2 border-red-200 rounded-2xl px-4 py-3 text-red-700 shadow-lg shadow-red-500/10">
              <div className="flex items-center gap-3">
                <span className="w-3 h-3 rounded-full bg-red-600 animate-ping" />
                <div>
                  <span className="text-xs font-bold text-[#0F172A] block">
                    Enregistrement en cours · {recordingSeconds}s
                  </span>
                  <span className="text-[11px] text-slate-500">
                    Parlez en Français, Derja tunisienne ou Arabe
                  </span>
                </div>
              </div>

              <div className="flex items-center gap-2">
                <select
                  aria-label="Langue vocale"
                  value={voiceMode}
                  onChange={(e) => setVoiceMode(e.target.value as VoiceNoteMode)}
                  className="text-xs font-semibold bg-slate-50 border border-slate-200 rounded-xl px-2.5 py-1.5 text-slate-700 focus:outline-hidden"
                >
                  <option value="auto">Auto (FR/TN)</option>
                  <option value="derja">Derja</option>
                  <option value="ar">العربية</option>
                  <option value="fr">Français</option>
                </select>
                <button
                  type="button"
                  onClick={cancelVoiceRecording}
                  className="px-3 py-1.5 text-xs text-slate-600 hover:bg-slate-100 rounded-xl font-semibold transition-colors"
                >
                  Annuler
                </button>
                <button
                  type="button"
                  onClick={stopVoiceRecording}
                  className="flex items-center gap-1.5 px-3.5 py-1.5 bg-red-600 hover:bg-red-700 text-white rounded-xl text-xs font-bold shadow-xs transition-colors"
                >
                  <StopCircle className="w-4 h-4" />
                  <span>Transcrire</span>
                </button>
              </div>
            </div>
          ) : (
            <div className="bg-white rounded-2xl border border-slate-200/90 focus-within:border-[#1D4ED8] focus-within:ring-4 focus-within:ring-blue-500/10 shadow-lg shadow-slate-900/5 transition-all p-2.5 sm:p-3 space-y-2">
              <textarea
                ref={textareaRef}
                value={input}
                dir="auto"
                rows={1}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    void handleSend();
                  }
                }}
                placeholder={
                  session.isAnonymous
                    ? 'Posez votre question (Français, العربية, Derja ou Arabizi)...'
                    : 'Poursuivez votre dossier Candidat ou posez une question...'
                }
                className="w-full px-2 py-1 text-sm text-[#0F172A] bg-transparent resize-none focus:outline-hidden placeholder:text-slate-400 leading-relaxed"
              />

              {/* Compact Bottom Toolbar */}
              <div className="flex flex-wrap items-center justify-between gap-2 pt-1.5 border-t border-slate-100">
                <div className="flex items-center gap-1.5">
                  {/* Campus Filter Pills */}
                  <div
                    role="group"
                    aria-label="Filtre campus"
                    className="flex items-center bg-slate-100/90 p-0.5 rounded-xl border border-slate-200/60"
                  >
                    {(['all', 'IIT', 'ISB', 'ISA'] as CampusScope[]).map((scope) => (
                      <button
                        key={scope}
                        type="button"
                        onClick={() => setCampusScope(scope)}
                        className={`px-2 sm:px-2.5 py-1 rounded-lg text-[11px] font-semibold transition-all ${campusPillClass(
                          scope,
                          campusScope === scope,
                        )}`}
                      >
                        {scope === 'all' ? 'Tous' : scope}
                      </button>
                    ))}
                  </div>

                  {/* Attach Transcript (VLM) */}
                  <button
                    type="button"
                    disabled={uploadingTranscript}
                    onClick={triggerTranscriptUploadPicker}
                    title={
                      session.isAnonymous
                        ? 'Connectez-vous en Candidat pour déposer votre relevé officiel'
                        : 'Téléverser votre relevé de notes (PDF, PNG, JPG)'
                    }
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:text-[#0F766E] hover:bg-teal-50 rounded-xl transition-colors disabled:opacity-40"
                  >
                    <Paperclip className="w-4 h-4" />
                    <span className="hidden sm:inline">Relevé</span>
                  </button>

                  {/* Voice Note (Whisper STT) */}
                  <button
                    type="button"
                    onClick={startVoiceRecording}
                    disabled={isTranscribing || isProcessingVoice}
                    title="Dicter une note vocale (FR / Derja / Arabe)"
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:text-[#1D4ED8] hover:bg-blue-50 rounded-xl transition-colors disabled:opacity-40"
                  >
                    <Mic className="w-4 h-4" />
                    <span className="hidden sm:inline">Vocal</span>
                  </button>
                </div>

                {/* Send Button */}
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={!input.trim() || sending}
                    onClick={() => void handleSend()}
                    className="inline-flex items-center gap-1.5 px-3.5 py-1.5 bg-[#0F2A5F] hover:bg-[#173B80] disabled:opacity-35 text-white rounded-xl text-xs font-semibold shadow-xs transition-all"
                  >
                    <span>Envoyer</span>
                    {sending ? (
                      <ArrowUpRight className="w-3.5 h-3.5 animate-pulse" />
                    ) : (
                      <Send className="w-3.5 h-3.5" />
                    )}
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* Subtle HITL & Privacy micro-caption */}
          <p className="text-[10px] text-center text-slate-400 mt-1.5">
            Réponses basées sur le catalogue officiel NAU · Décision finale d’admission prise
            exclusivement par le Responsable humain.
          </p>
        </div>
      </div>
    </div>
  );
};
