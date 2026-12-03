'use client';

import React, { useEffect, useState } from 'react';
import { Award, X } from 'lucide-react';
import { Header } from '@/components/common/Header';
import { PipelineIndicator } from '@/components/common/PipelineIndicator';
import { ChatContainer } from '@/components/chat/ChatContainer';
import { AuthModal } from '@/components/auth/AuthModal';
import { authService } from '@/services/auth-service';
import { chatService } from '@/services/chat-service';
import { CandidateStatus, TrackRecommendation, UserSession } from '@/types';

export default function CandidatePage() {
  const [session, setSession] = useState<UserSession>(() => authService.getSession());
  const [isAuthOpen, setIsAuthOpen] = useState(false);
  const [status, setStatus] = useState<CandidateStatus>(() => {
    const initial = authService.getSession();
    return initial.status || (initial.isAnonymous ? 'ANONYMOUS' : 'AUTHENTICATED');
  });
  const [selectedTrack, setSelectedTrack] = useState<TrackRecommendation | null>(null);
  const [chatResetKey, setChatResetKey] = useState(0);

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

  const handleAuthSuccess = (newSession: UserSession) => {
    setSession(newSession);
    setStatus(newSession.status || 'AUTHENTICATED');
  };

  const handleLogout = () => {
    chatService.resetHistory();
    const visitorSession = authService.logout();
    setSession(visitorSession);
    setStatus('ANONYMOUS');
    setSelectedTrack(null);
    setChatResetKey((prev) => prev + 1);
  };

  const handleNewChat = () => {
    chatService.resetHistory();
    setSelectedTrack(null);
    setChatResetKey((prev) => prev + 1);
  };

  const handleTrackSelected = (track: TrackRecommendation) => {
    setSelectedTrack(track);
    if (session.isAnonymous) {
      setStatus('ORIENTED');
      setIsAuthOpen(true);
    } else {
      setStatus('AUTHENTICATED');
    }
  };

  return (
    <div className="h-dvh flex flex-col overflow-hidden bg-[#F8FAFC]">
      <Header
        session={session}
        onOpenAuth={() => setIsAuthOpen(true)}
        onLogout={handleLogout}
      />

      <PipelineIndicator currentStatus={status} />

      {selectedTrack && (
        <div className="bg-blue-50/90 border-b border-blue-200/80 text-[#0F2A5F] text-xs px-4 py-1.5 flex-shrink-0">
          <div className="max-w-3xl mx-auto flex items-center justify-between gap-3">
            <div className="flex items-center gap-2 min-w-0">
              <Award className="w-3.5 h-3.5 text-[#1D4ED8] flex-shrink-0" />
              <span className="truncate">
                Présélection : <strong>{selectedTrack.trackName}</strong> ({selectedTrack.school})
              </span>
            </div>
            <button
              type="button"
              onClick={() => setSelectedTrack(null)}
              className="p-1 text-slate-500 hover:text-slate-800 rounded-md hover:bg-blue-100/70 transition-colors flex-shrink-0"
              title="Retirer la présélection"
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
          onOpenAuth={() => setIsAuthOpen(true)}
          onTrackSelected={handleTrackSelected}
          onStatusChange={setStatus}
          onNewChat={handleNewChat}
        />
      </main>

      <AuthModal
        isOpen={isAuthOpen}
        onClose={() => setIsAuthOpen(false)}
        onSuccess={handleAuthSuccess}
      />
    </div>
  );
}
