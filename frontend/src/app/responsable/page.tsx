'use client';

import React, { useEffect, useState } from 'react';
import Link from 'next/link';
import Image from 'next/image';
import { Lock, ShieldCheck, ArrowLeft, Sparkles } from 'lucide-react';
import { Header } from '@/components/common/Header';
import { ResponsableDashboard } from '@/components/responsable/ResponsableDashboard';
import { AuthModal } from '@/components/auth/AuthModal';
import { authService } from '@/services/auth-service';
import { chatService } from '@/services/chat-service';
import { UserSession } from '@/types';

const SSR_VISITOR_SESSION: UserSession = {
  id: 'ssr-visitor',
  role: 'VISITOR',
  actorStage: 'VISITOR',
  status: 'ANONYMOUS',
  isAnonymous: true,
};

export default function ResponsablePage() {
  const [session, setSession] = useState<UserSession>(SSR_VISITOR_SESSION);
  const [isAuthOpen, setIsAuthOpen] = useState(false);
  const [loadingDemo, setLoadingDemo] = useState(false);
  const [demoError, setDemoError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    Promise.resolve(authService.getSession()).then((stored) => {
      if (!cancelled) {
        setSession(stored);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const isAuthorizedResponsable = Boolean(
    session && !session.isAnonymous && session.role === 'RESPONSABLE',
  );

  const handleAuthSuccess = (newSession: UserSession) => {
    setSession(newSession);
  };

  const handleLogout = () => {
    chatService.resetHistory();
    const visitorSession = authService.logout();
    setSession(visitorSession);
  };

  const handleQuickStaffLogin = async (school: 'IIT' | 'ISB' | 'ISA') => {
    setLoadingDemo(true);
    setDemoError(null);
    try {
      const nextSession = await authService.loginAsResponsableDemo(school);
      setSession(nextSession);
    } catch (err: unknown) {
      setDemoError(
        err instanceof Error
          ? err.message
          : 'Impossible de connecter le compte Responsable.',
      );
    } finally {
      setLoadingDemo(false);
    }
  };

  return (
    <div className="min-h-screen flex flex-col bg-campus-mesh">
      <Header
        session={session}
        onOpenAuth={() => setIsAuthOpen(true)}
        onLogout={handleLogout}
      />

      <main className="flex-1 flex flex-col">
        {isAuthorizedResponsable ? (
          <ResponsableDashboard
            session={session}
            onOpenAuth={() => setIsAuthOpen(true)}
          />
        ) : (
          <div className="flex-1 flex items-center justify-center p-4 sm:p-8">
            <div className="max-w-lg w-full bg-white rounded-3xl border border-slate-200/90 shadow-xl shadow-slate-900/5 overflow-hidden animate-modal-enter">
              <div className="relative h-44 w-full">
                <Image
                  src="/images/nau-real-campus.webp"
                  alt="Campus North American Private University — IIT & ISB Sfax"
                  fill
                  sizes="512px"
                  className="object-cover"
                  priority
                />
                <div className="absolute inset-0 bg-gradient-to-t from-[#163F82]/95 via-[#1B4D9B]/70 to-[#163F82]/30" />
                <div className="absolute top-4 left-5">
                  <Image
                    src="/images/logo-iit-blanc.png"
                    alt="IIT — Institut International de Technologie Sfax"
                    width={126}
                    height={34}
                    style={{ width: 'auto', height: '32px' }}
                    className="object-contain drop-shadow-sm"
                  />
                </div>
                <div className="absolute bottom-4 left-5 right-5 flex items-center justify-between text-white">
                  <div className="flex items-center gap-2.5">
                    <span className="p-2 rounded-xl bg-[#E5AD06]/20 backdrop-blur-sm border border-[#E5AD06]/50 text-[#E5AD06]">
                      <Lock className="w-4 h-4" />
                    </span>
                    <div>
                      <h1 className="text-base font-bold leading-tight">
                        Accès Réservé — Responsables NAU
                      </h1>
                      <p className="text-[11px] text-blue-100">
                        Décisions d’admission &amp; gestion officielle du catalogue
                      </p>
                    </div>
                  </div>
                </div>
              </div>

              <div className="p-6 space-y-4">
                <p className="text-xs sm:text-sm text-slate-600 leading-relaxed">
                  Cet espace est strictement protégé pour les{' '}
                  <strong>Responsables Pédagogiques NAU (IIT · ISB · ISA)</strong> afin de
                  superviser les candidatures, signer les décisions d’admission et mettre à jour
                  les documents officiels.
                </p>

                {demoError && (
                  <div className="p-3 rounded-xl bg-red-50 border border-red-200 text-xs text-red-700">
                    {demoError}
                  </div>
                )}

                <div className="space-y-2">
                  <div className="text-[11px] font-bold uppercase tracking-wider text-slate-500">
                    Connexion Staff par établissement (Démonstration)
                  </div>
                  <div className="grid grid-cols-3 gap-2">
                    <button
                      type="button"
                      disabled={loadingDemo}
                      onClick={() => void handleQuickStaffLogin('IIT')}
                      className="py-2.5 px-3 rounded-xl bg-blue-50 hover:bg-[#1D4ED8] hover:text-white text-[#1D4ED8] border border-blue-200 text-xs font-bold transition-all flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      <ShieldCheck className="w-3.5 h-3.5" />
                      <span>Resp. IIT</span>
                    </button>
                    <button
                      type="button"
                      disabled={loadingDemo}
                      onClick={() => void handleQuickStaffLogin('ISB')}
                      className="py-2.5 px-3 rounded-xl bg-teal-50 hover:bg-[#0F766E] hover:text-white text-[#0F766E] border border-teal-200 text-xs font-bold transition-all flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      <ShieldCheck className="w-3.5 h-3.5" />
                      <span>Resp. ISB</span>
                    </button>
                    <button
                      type="button"
                      disabled={loadingDemo}
                      onClick={() => void handleQuickStaffLogin('ISA')}
                      className="py-2.5 px-3 rounded-xl bg-amber-50 hover:bg-[#D97706] hover:text-white text-[#D97706] border border-amber-200 text-xs font-bold transition-all flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      <ShieldCheck className="w-3.5 h-3.5" />
                      <span>Resp. ISA</span>
                    </button>
                  </div>
                </div>

                <div className="pt-2 flex flex-wrap items-center justify-between gap-3 border-t border-slate-100">
                  <Link
                    href="/"
                    className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-600 hover:text-[#0F2A5F] transition-colors"
                  >
                    <ArrowLeft className="w-3.5 h-3.5" />
                    <span>Retour à l’Orientation IA</span>
                  </Link>
                  <button
                    type="button"
                    onClick={() => setIsAuthOpen(true)}
                    className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-[#0F2A5F] hover:bg-[#173B80] text-white text-xs font-semibold transition-colors"
                  >
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>Connexion par Email OTP</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}
      </main>

      <AuthModal
        isOpen={isAuthOpen}
        onClose={() => setIsAuthOpen(false)}
        onSuccess={handleAuthSuccess}
      />
    </div>
  );
}
