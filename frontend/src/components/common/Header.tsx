'use client';

import React, { useSyncExternalStore } from 'react';
import Link from 'next/link';
import Image from 'next/image';
import { usePathname } from 'next/navigation';
import { ShieldCheck, LogOut, LogIn, Globe } from 'lucide-react';
import { UserSession } from '@/types';
import { UiLang, useLanguage } from '@/lib/i18n';

interface HeaderProps {
  session?: UserSession;
  onOpenAuth: () => void;
  onLogout: () => void;
}

const LANG_OPTIONS: { code: UiLang; label: string }[] = [
  { code: 'fr', label: 'FR' },
  { code: 'en', label: 'EN' },
  { code: 'ar', label: 'عربي' },
];

const emptySubscribe = () => () => {};

export const Header: React.FC<HeaderProps> = ({ session, onOpenAuth, onLogout }) => {
  const pathname = usePathname();
  const { lang, setLang, t } = useLanguage();
  const isHydrated = useSyncExternalStore(
    emptySubscribe,
    () => true,
    () => false,
  );
  const isAuthenticated = isHydrated && Boolean(session && !session.isAnonymous);
  const isResponsable = Boolean(isAuthenticated && session?.role === 'RESPONSABLE');

  return (
    <header className="h-[74px] sm:h-20 bg-gradient-to-r from-[#163F82] via-[#1B4D9B] to-[#1D4ED8] text-white shadow-md border-b border-white/15 sticky top-0 z-40 flex-shrink-0">
      <div className="max-w-7xl mx-auto px-4 sm:px-6 h-full flex items-center justify-between gap-3">
        {/* Official IIT Sfax White Logo + Subtle SmartCampus AI Tag */}
        <Link href="/" className="flex items-center gap-3.5 group">
          <Image
            src="/images/logo-iit-blanc.png"
            alt="IIT — Institut International de Technologie Sfax"
            width={210}
            height={56}
            priority
            style={{ width: 'auto', height: '54px' }}
            className="object-contain transition-transform duration-200 group-hover:scale-[1.03] drop-shadow-xs"
          />
          <span className="hidden sm:inline-flex items-center gap-2 text-xs font-semibold tracking-wide text-white px-3 py-1 rounded-full bg-white/12 border border-white/25 backdrop-blur-xs">
            <span className="w-2 h-2 rounded-full bg-[#E5AD06]" />
            <span>SmartCampus AI</span>
          </span>
        </Link>

        {/* Right Cluster: 3-Language Switcher + Official IIT Gold Auth CTA (+ Responsable Portal ONLY for Responsables) */}
        <div className="flex items-center gap-2 sm:gap-3">
          {isResponsable && (
            <Link
              href="/responsable"
              className={`px-3 py-1.5 rounded-full text-xs font-semibold transition-all flex items-center gap-1.5 border ${
                pathname.startsWith('/responsable')
                  ? 'bg-[#E5AD06] text-[#0F172A] border-[#E5AD06] shadow-xs'
                  : 'bg-white/12 text-white border-white/25 hover:bg-white/20'
              }`}
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">{t.responsablePortal}</span>
            </Link>
          )}

          {/* Crisp Translucent 3-Language Switcher (FR | EN | عربي) */}
          <div
            role="group"
            aria-label="Language"
            className="flex items-center gap-0.5 bg-white/12 backdrop-blur-sm p-0.5 rounded-full border border-white/20"
          >
            <Globe className="w-3.5 h-3.5 text-white/75 mx-1.5 hidden sm:block" />
            {LANG_OPTIONS.map((opt) => (
              <button
                key={opt.code}
                type="button"
                onClick={() => setLang(opt.code)}
                className={`px-2.5 py-1 rounded-full text-[11px] font-bold transition-all ${
                  lang === opt.code
                    ? 'bg-white text-[#163F82] shadow-xs'
                    : 'text-white/85 hover:text-white hover:bg-white/10'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>

          {isAuthenticated && session ? (
            <div className="flex items-center gap-2">
              <div className="hidden sm:flex items-center gap-2 px-3 py-1 rounded-full bg-white/12 border border-white/20 backdrop-blur-xs">
                <span
                  className={`w-2 h-2 rounded-full ${
                    isResponsable ? 'bg-emerald-400' : 'bg-[#E5AD06]'
                  }`}
                />
                <span className="text-xs font-semibold text-white max-w-[130px] truncate">
                  {session.fullName || session.email}
                </span>
              </div>
              <button
                type="button"
                onClick={onLogout}
                title={t.logout}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-white/95 hover:text-white bg-white/12 hover:bg-red-500/80 border border-white/25 hover:border-red-400 rounded-full transition-colors"
              >
                <LogOut className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">{t.logout}</span>
              </button>
            </div>
          ) : (
            <button
              type="button"
              onClick={onOpenAuth}
              className="flex items-center gap-1.5 px-4 py-1.5 bg-[#E5AD06] hover:bg-[#D19B00] text-[#0F172A] rounded-full text-xs font-bold shadow-sm transition-all"
            >
              <LogIn className="w-3.5 h-3.5" />
              <span>{t.login}</span>
            </button>
          )}
        </div>
      </div>
    </header>
  );
};
