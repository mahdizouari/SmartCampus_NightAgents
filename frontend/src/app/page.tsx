'use client';

import React, { useEffect, useRef, useState } from 'react';
import { Award, CheckCircle2, Pause, Play, X } from 'lucide-react';
import { Header } from '@/components/common/Header';
import { ChatContainer } from '@/components/chat/ChatContainer';
import { StudentJourneyTab } from '@/components/chat/StudentJourneyDrawer';
import { AuthModal, AuthTriggerReason } from '@/components/auth/AuthModal';
import { authService } from '@/services/auth-service';
import { chatService } from '@/services/chat-service';
import { useLanguage } from '@/lib/i18n';
import { CandidateStatus, TrackRecommendation, UserSession } from '@/types';

const SSR_VISITOR_SESSION: UserSession = {
  id: 'ssr-visitor',
  role: 'VISITOR',
  actorStage: 'VISITOR',
  status: 'ANONYMOUS',
  isAnonymous: true,
};

export default function CandidatePage() {
  const { t } = useLanguage();
  const [session, setSession] = useState<UserSession>(SSR_VISITOR_SESSION);
  const [isAuthOpen, setIsAuthOpen] = useState(false);
  const [authTriggerReason, setAuthTriggerReason] = useState<AuthTriggerReason>(null);
  const [mergeBanner, setMergeBanner] = useState<string | null>(null);
  const [resumeJourneyTab, setResumeJourneyTab] = useState<StudentJourneyTab | null>(null);
  const [, setStatus] = useState<CandidateStatus>('ANONYMOUS');
  const [selectedTrack, setSelectedTrack] = useState<TrackRecommendation | null>(null);
  const [chatResetKey, setChatResetKey] = useState(0);
  const [videoPlaying, setVideoPlaying] = useState(true);
  const videoRef = useRef<HTMLVideoElement>(null);

  // Initialize / refresh the 7-day signed Visitor guest session asynchronously on mount
  useEffect(() => {
    let cancelled = false;
    authService.ensureGuestSession().then((ensured) => {
      if (!cancelled) {
        setSession(ensured);
        if (ensured.status) {
          setStatus(ensured.status);
        }
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const toggleBackgroundVideo = () => {
    const vid = videoRef.current;
    if (!vid) return;
    if (vid.paused) {
      void vid.play();
      setVideoPlaying(true);
    } else {
      vid.pause();
      setVideoPlaying(false);
    }
  };

  const openAuthModal = (reason: AuthTriggerReason = null) => {
    setAuthTriggerReason(reason);
    setIsAuthOpen(true);
  };

  const handleAuthSuccess = (newSession: UserSession) => {
    const previousReason = authTriggerReason;
    setSession(newSession);
    setStatus(newSession.status || 'AUTHENTICATED');
    setAuthTriggerReason(null);
    if (newSession.sessionMerged) {
      setMergeBanner(t.authMergeSuccessBanner(newSession.turnsMerged || 0));
    }
    if (previousReason === 'BOOK_SLOT') {
      setResumeJourneyTab('rdv');
    } else if (
      previousReason === 'CONFIRM_SHORTLIST' ||
      previousReason === 'PREINSCRIPTION'
    ) {
      setResumeJourneyTab('prefill');
    }
  };

  const handleLogout = () => {
    chatService.resetHistory();
    const visitorSession = authService.logout();
    setSession(visitorSession);
    setStatus('ANONYMOUS');
    setSelectedTrack(null);
    setMergeBanner(null);
    setResumeJourneyTab(null);
    setAuthTriggerReason(null);
    setChatResetKey((prev) => prev + 1);
  };

  const handleNewChat = () => {
    chatService.startNewConversation();
    setSelectedTrack(null);
    setMergeBanner(null);
    setResumeJourneyTab(null);
    setChatResetKey((prev) => prev + 1);
  };

  const handleTrackSelected = (track: TrackRecommendation) => {
    setSelectedTrack(track);
    if (session.isAnonymous) {
      setStatus('ORIENTED');
      openAuthModal('CONFIRM_SHORTLIST');
    } else {
      setStatus('AUTHENTICATED');
    }
  };

  return (
    <div className="h-dvh flex flex-col overflow-hidden relative bg-[#F4F7FB]">
      {/* Live Full-Bleed IIT Sfax Campus Drone Video Background */}
      <div className="fixed inset-0 z-0 pointer-events-none select-none overflow-hidden">
        <video
          ref={videoRef}
          autoPlay
          loop
          muted
          playsInline
          poster="/images/nau-real-campus.webp"
          src="/videos/iit-campus.mp4"
          className="w-full h-full object-cover object-center"
        />
        {/* Crystal-sharp subtle vignette (zero blur) keeping HD drone footage crisp while grounding cards */}
        <div className="absolute inset-0 bg-gradient-to-b from-[#0F2A5F]/10 via-white/8 to-white/55" />
      </div>

      {/* Foreground Content Layer */}
      <div className="relative z-10 flex flex-col h-full min-h-0">
        <Header
          session={session}
          onOpenAuth={() => openAuthModal(null)}
          onLogout={handleLogout}
        />

        {mergeBanner && (
          <div className="bg-emerald-50/95 backdrop-blur-md border-b border-emerald-200 text-emerald-900 text-xs px-4 py-1.5 flex-shrink-0">
            <div className="max-w-3xl mx-auto flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 min-w-0">
                <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600 flex-shrink-0" />
                <span className="truncate font-medium">{mergeBanner}</span>
              </div>
              <button
                type="button"
                onClick={() => setMergeBanner(null)}
                className="p-1 text-emerald-700 hover:text-emerald-950 rounded-md hover:bg-emerald-100 transition-colors flex-shrink-0"
                aria-label={t.cancel}
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        )}

        {selectedTrack && (
          <div className="bg-white/92 backdrop-blur-md border-b border-blue-200/80 text-[#163F82] text-xs px-4 py-1.5 flex-shrink-0">
            <div className="max-w-3xl mx-auto flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 min-w-0">
                <Award className="w-3.5 h-3.5 text-[#1B4D9B] flex-shrink-0" />
                <span className="truncate">
                  {t.selectedTrackPrefix} <strong>{selectedTrack.trackName}</strong> (
                  {selectedTrack.school})
                </span>
              </div>
              <button
                type="button"
                onClick={() => setSelectedTrack(null)}
                className="p-1 text-slate-500 hover:text-slate-800 rounded-md hover:bg-blue-50 transition-colors flex-shrink-0"
                title={t.clearSelection}
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        )}

        <main className="flex-1 min-h-0 flex flex-col">
          <ChatContainer
            key={chatResetKey}
            session={session}
            onOpenAuth={openAuthModal}
            onTrackSelected={handleTrackSelected}
            onStatusChange={setStatus}
            onNewChat={handleNewChat}
            resumeJourneyTab={resumeJourneyTab}
            onResumeHandled={() => setResumeJourneyTab(null)}
          />
        </main>
      </div>

      {/* Subtle Floating Background Video Play/Pause Toggle */}
      <button
        type="button"
        onClick={toggleBackgroundVideo}
        aria-label={videoPlaying ? 'Pause campus video' : 'Play campus video'}
        title={videoPlaying ? 'Pause campus video' : 'Play campus video'}
        className="fixed bottom-3 right-3 z-30 inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-full bg-white/80 hover:bg-white text-[#163F82] border border-slate-200/90 shadow-sm backdrop-blur-md text-[11px] font-semibold transition-all"
      >
        {videoPlaying ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
        <span className="hidden sm:inline">IIT Campus</span>
      </button>

      <AuthModal
        isOpen={isAuthOpen}
        triggerReason={authTriggerReason}
        onClose={() => {
          setIsAuthOpen(false);
          setAuthTriggerReason(null);
        }}
        onSuccess={handleAuthSuccess}
      />
    </div>
  );
}
