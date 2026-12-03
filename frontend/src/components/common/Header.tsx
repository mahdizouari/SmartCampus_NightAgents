'use client';

import React from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { GraduationCap, Sparkles, UserCheck, ShieldCheck, LogOut } from 'lucide-react';
import { UserSession } from '@/types';

interface HeaderProps {
  session?: UserSession;
  onOpenAuth: () => void;
  onLogout: () => void;
}

export const Header: React.FC<HeaderProps> = ({ session, onOpenAuth, onLogout }) => {
  const pathname = usePathname();
  const isAuthenticated = Boolean(session && !session.isAnonymous);

  return (
    <header className="h-14 border-b border-slate-200/90 bg-white/90 backdrop-blur-md sticky top-0 z-40 flex-shrink-0">
      <div className="max-w-7xl mx-auto px-4 sm:px-6 h-full flex items-center justify-between gap-3">
        {/* Brand Identity — NAU SmartCampus */}
        <Link href="/" className="flex items-center gap-2.5 group">
          <div className="w-9 h-9 rounded-xl bg-gradient-to-br from-[#0F2A5F] to-[#1D4ED8] flex items-center justify-center text-white shadow-sm shadow-[#0F2A5F]/20 group-hover:scale-105 transition-transform">
            <GraduationCap className="w-5 h-5" />
          </div>
          <div className="leading-tight">
            <div className="flex items-center gap-1.5">
              <span className="font-bold text-sm sm:text-base text-[#0F172A] tracking-tight">
                SmartCampus
              </span>
              <span className="text-[10px] font-bold px-1.5 py-0.5 rounded-full bg-blue-50 text-[#1D4ED8] border border-blue-200/80">
                AI
              </span>
            </div>
            <div className="hidden sm:flex items-center gap-1 text-[10px] font-semibold text-slate-500">
              <span className="text-[#1D4ED8]">IIT</span>
              <span>·</span>
              <span className="text-[#0F766E]">ISB</span>
              <span>·</span>
              <span className="text-[#D97706]">ISA</span>
              <span className="text-slate-400">· NAU</span>
            </div>
          </div>
        </Link>

        {/* Clean Center Navigation */}
        <nav
          aria-label="Navigation principale"
          className="flex items-center gap-1 bg-slate-100/80 p-1 rounded-xl border border-slate-200/70"
        >
          <Link
            href="/"
            className={`px-2.5 sm:px-3.5 py-1 rounded-lg text-xs font-semibold transition-all flex items-center gap-1.5 ${
              pathname === '/'
                ? 'bg-white text-[#0F2A5F] shadow-xs'
                : 'text-slate-600 hover:text-[#0F172A]'
            }`}
          >
            <Sparkles className="w-3.5 h-3.5 text-[#1D4ED8]" />
            <span>Orientation</span>
          </Link>
          <Link
            href="/responsable"
            className={`px-2.5 sm:px-3.5 py-1 rounded-lg text-xs font-semibold transition-all flex items-center gap-1.5 ${
              pathname.startsWith('/responsable')
                ? 'bg-white text-[#0F2A5F] shadow-xs'
                : 'text-slate-600 hover:text-[#0F172A]'
            }`}
          >
            <ShieldCheck className="w-3.5 h-3.5 text-[#0F766E]" />
            <span className="hidden xs:inline sm:inline">Espace Responsable</span>
            <span className="sm:hidden">Responsable</span>
          </Link>
        </nav>

        {/* Actor Action */}
        <div className="flex items-center gap-2">
          {isAuthenticated && session ? (
            <div className="flex items-center gap-2">
              <div className="hidden sm:flex items-center gap-2 px-2.5 py-1 rounded-full bg-slate-50 border border-slate-200">
                <span
                  className={`w-2 h-2 rounded-full ${
                    session.role === 'RESPONSABLE' ? 'bg-emerald-500' : 'bg-[#1D4ED8]'
                  }`}
                />
                <span className="text-xs font-semibold text-slate-800 max-w-[140px] truncate">
                  {session.fullName || session.email}
                </span>
                <span className="text-[10px] font-bold uppercase text-slate-500">
                  {session.role === 'RESPONSABLE' ? session.school || 'NAU' : 'Candidat'}
                </span>
              </div>
              <button
                type="button"
                onClick={onLogout}
                title="Déconnexion"
                className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-semibold text-slate-600 hover:text-red-600 border border-slate-200 rounded-xl hover:bg-red-50 hover:border-red-200 transition-colors"
              >
                <LogOut className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">Déconnexion</span>
              </button>
            </div>
          ) : (
            <button
              type="button"
              onClick={onOpenAuth}
              className="flex items-center gap-1.5 px-3.5 py-1.5 bg-[#0F2A5F] hover:bg-[#173B80] text-white rounded-xl text-xs font-semibold shadow-xs transition-all"
            >
              <UserCheck className="w-3.5 h-3.5" />
              <span>Espace Candidat</span>
            </button>
          )}
        </div>
      </div>
    </header>
  );
};
