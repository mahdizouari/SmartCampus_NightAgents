'use client';

import React, { useState } from 'react';
import { X, Mail, KeyRound, ArrowRight, ShieldCheck, CheckCircle2, User } from 'lucide-react';
import { formatErrorMessage } from '@/lib/api-error';
import { authService } from '@/services/auth-service';
import { UserSession } from '@/types';

interface AuthModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: (session: UserSession) => void;
}

export const AuthModal: React.FC<AuthModalProps> = ({ isOpen, onClose, onSuccess }) => {
  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [acceptConsent, setAcceptConsent] = useState(true);
  const [step, setStep] = useState<'EMAIL' | 'OTP'>('EMAIL');
  const [loading, setLoading] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  if (!isOpen) return null;

  const handleRequestOtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!email || !email.includes('@')) {
      setErrorMsg('Veuillez saisir une adresse email valide.');
      return;
    }
    if (!acceptConsent) {
      setErrorMsg('Veuillez accepter le consentement INPDP (Loi n° 2004-63) pour devenir Candidat.');
      return;
    }
    setLoading(true);
    setFeedback(null);
    setErrorMsg(null);
    try {
      const res = await authService.requestEmailOtp(email);
      setFeedback(res.message);
      if (res.devOtpCode) {
        setCode(res.devOtpCode);
      }
      setStep('OTP');
    } catch (err: unknown) {
      setErrorMsg(formatErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  const handleVerifyOtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!code || code.trim().length !== 6) {
      setErrorMsg('Veuillez saisir le code à 6 chiffres reçu.');
      return;
    }
    setLoading(true);
    setErrorMsg(null);
    try {
      const session = await authService.verifyEmailOtp(email, code.trim(), {
        fullName,
        acceptConsent,
      });
      onSuccess(session);
      onClose();
    } catch (err: unknown) {
      setErrorMsg(formatErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  const handleResponsableDemoLogin = async () => {
    setLoading(true);
    setErrorMsg(null);
    setFeedback(null);
    try {
      const session = await authService.loginAsResponsableDemo('IIT');
      onSuccess(session);
      onClose();
    } catch (err: unknown) {
      setErrorMsg(formatErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/35 backdrop-blur-xs">
      <div className="bg-white rounded-3xl shadow-2xl shadow-slate-900/10 border border-slate-200/90 w-full max-w-md overflow-hidden relative animate-modal-enter">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-5 border-b border-slate-100 bg-gradient-to-b from-slate-50/70 to-white">
          <div>
            <h3 className="font-bold text-[#0F172A] text-lg">Espace Candidat NAU</h3>
            <p className="text-xs text-slate-600 font-medium mt-0.5">
              Connexion sécurisée par OTP · Historique préservé
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Fermer"
            className="p-1.5 rounded-xl text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Informative Banner (Give-or-Keep) */}
        <div className="bg-blue-50/70 p-3.5 mx-6 mt-4 rounded-2xl border border-blue-200/70 flex items-start gap-2.5">
          <CheckCircle2 className="w-4 h-4 text-[#1D4ED8] mt-0.5 flex-shrink-0" />
          <p className="text-xs text-[#0F2A5F] leading-relaxed font-medium">
            Votre conversation d’orientation actuelle reste conservée et associée automatiquement à
            votre dossier pour déposer votre relevé de notes.
          </p>
        </div>

        {/* Content */}
        <div className="p-6">
          {step === 'EMAIL' ? (
            <form onSubmit={handleRequestOtp} className="space-y-4">
              <div>
                <label className="block text-[11px] font-bold text-slate-600 uppercase tracking-wide mb-1.5">
                  Nom complet (optionnel)
                </label>
                <div className="relative">
                  <User className="w-4 h-4 text-slate-400 absolute left-3.5 top-3" />
                  <input
                    type="text"
                    value={fullName}
                    onChange={(e) => setFullName(e.target.value)}
                    placeholder="Ex. : Amine Ben Salah"
                    className="w-full pl-10 pr-3.5 py-2.5 bg-slate-50/70 border border-slate-200 rounded-xl text-sm focus:bg-white focus:outline-hidden focus:ring-4 focus:ring-blue-500/10 focus:border-[#1D4ED8] transition-all text-[#0F172A]"
                  />
                </div>
              </div>

              <div>
                <label className="block text-[11px] font-bold text-slate-600 uppercase tracking-wide mb-1.5">
                  Adresse email
                </label>
                <div className="relative">
                  <Mail className="w-4 h-4 text-slate-400 absolute left-3.5 top-3" />
                  <input
                    type="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="prenom.nom@candidat.tn"
                    required
                    className="w-full pl-10 pr-3.5 py-2.5 bg-slate-50/70 border border-slate-200 rounded-xl text-sm focus:bg-white focus:outline-hidden focus:ring-4 focus:ring-blue-500/10 focus:border-[#1D4ED8] transition-all text-[#0F172A]"
                  />
                </div>
              </div>

              <label className="flex items-start gap-2.5 p-3 bg-slate-50/80 border border-slate-200/80 rounded-xl cursor-pointer hover:border-slate-300 transition-colors">
                <input
                  type="checkbox"
                  checked={acceptConsent}
                  onChange={(e) => setAcceptConsent(e.target.checked)}
                  className="mt-0.5 rounded border-slate-300 text-[#0F2A5F] focus:ring-[#1D4ED8]"
                />
                <span className="text-[11px] text-slate-600 leading-snug">
                  Consentement <strong>INPDP (Loi n° 2004-63)</strong> : j’autorise le traitement
                  de ma session d’orientation et l’analyse de mon relevé pour ma candidature NAU.
                </span>
              </label>

              {errorMsg && (
                <div className="text-xs text-red-700 bg-red-50 border border-red-200 p-3 rounded-xl">
                  {errorMsg}
                </div>
              )}
              {feedback && (
                <div className="text-xs text-[#1D4ED8] bg-blue-50 p-3 rounded-xl">{feedback}</div>
              )}

              <button
                type="submit"
                disabled={loading}
                className="w-full flex items-center justify-center gap-2 py-2.5 bg-[#0F2A5F] hover:bg-[#173B80] text-white rounded-xl text-sm font-semibold shadow-sm transition-all disabled:opacity-50"
              >
                <span>{loading ? 'Envoi en cours…' : 'Recevoir mon code (OTP)'}</span>
                <ArrowRight className="w-4 h-4" />
              </button>
            </form>
          ) : (
            <form onSubmit={handleVerifyOtp} className="space-y-4">
              <div>
                <label className="block text-[11px] font-bold text-slate-600 uppercase tracking-wide mb-1.5">
                  Code à 6 chiffres
                </label>
                <div className="relative">
                  <KeyRound className="w-4 h-4 text-slate-400 absolute left-3.5 top-3" />
                  <input
                    type="text"
                    maxLength={6}
                    value={code}
                    onChange={(e) => setCode(e.target.value)}
                    placeholder="123456"
                    required
                    className="w-full pl-10 pr-3.5 py-2.5 bg-slate-50 border border-slate-200 rounded-xl text-base tracking-[0.28em] font-mono text-center focus:bg-white focus:outline-hidden focus:ring-4 focus:ring-blue-500/10 focus:border-[#1D4ED8] transition-all text-[#0F172A] font-bold"
                  />
                </div>
                <p className="text-[11px] text-slate-600 mt-1.5 font-medium">
                  Code envoyé à <strong>{email}</strong>
                </p>
              </div>

              {feedback && (
                <div className="text-xs text-[#1D4ED8] bg-blue-50 p-3 rounded-xl">{feedback}</div>
              )}
              {errorMsg && (
                <div className="text-xs text-red-700 bg-red-50 border border-red-200 p-3 rounded-xl">
                  {errorMsg}
                </div>
              )}

              <button
                type="submit"
                disabled={loading}
                className="w-full flex items-center justify-center gap-2 py-2.5 bg-[#0F2A5F] hover:bg-[#173B80] text-white rounded-xl text-sm font-semibold shadow-sm transition-all disabled:opacity-50"
              >
                <span>{loading ? 'Activation…' : 'Activer mon espace Candidat'}</span>
                <ArrowRight className="w-4 h-4" />
              </button>

              <button
                type="button"
                onClick={() => {
                  setStep('EMAIL');
                  setErrorMsg(null);
                }}
                className="w-full text-center text-xs text-slate-500 hover:text-[#0F172A]"
              >
                Modifier l’adresse email
              </button>
            </form>
          )}

          {/* Quick Responsable Demo Login shortcut */}
          <div className="mt-5 pt-4 border-t border-slate-100">
            <button
              onClick={() => void handleResponsableDemoLogin()}
              disabled={loading}
              type="button"
              className="w-full flex items-center justify-center gap-2 py-2 bg-slate-50 hover:bg-slate-100 border border-slate-200 disabled:opacity-50 text-slate-700 rounded-xl text-xs font-semibold transition-colors"
            >
              <ShieldCheck className="w-3.5 h-3.5 text-[#0F766E]" />
              <span>Accès Démo : Responsable IIT</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
