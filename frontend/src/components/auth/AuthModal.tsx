'use client';

import React, { useEffect, useRef, useState } from 'react';
import Image from 'next/image';
import {
  X,
  Mail,
  ArrowRight,
  CheckCircle2,
  User,
  Sparkles,
  FileCheck2,
  CalendarCheck2,
  ShieldCheck,
  ArrowLeft,
  Lock,
} from 'lucide-react';
import { formatErrorMessage } from '@/lib/api-error';
import { authService } from '@/services/auth-service';
import { useLanguage } from '@/lib/i18n';
import { VisionMascot } from '@/components/chat/VisionMascot';
import { UserSession } from '@/types';

export type AuthTriggerReason =
  | 'AUTH_REQUIRED'
  | 'UPLOAD_RELEVE'
  | 'CONFIRM_SHORTLIST'
  | 'PREINSCRIPTION'
  | 'BOOK_SLOT'
  | null;

interface GoogleCredentialResponse {
  credential?: string;
}

interface GoogleAccountsIdApi {
  initialize: (config: {
    client_id: string;
    callback: (response: GoogleCredentialResponse) => void;
  }) => void;
  renderButton: (
    parent: HTMLElement,
    options: {
      theme?: 'outline' | 'filled_blue' | 'filled_black';
      size?: 'large' | 'medium' | 'small';
      shape?: 'pill' | 'rectangular';
      text?: 'signin_with' | 'signup_with' | 'continue_with';
      width?: number;
    },
  ) => void;
}

declare global {
  interface Window {
    google?: {
      accounts?: {
        id?: GoogleAccountsIdApi;
      };
    };
  }
}

interface AuthModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: (session: UserSession) => void;
  triggerReason?: AuthTriggerReason;
}

const OTP_LENGTH = 6;
const GOOGLE_CLIENT_ID = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID?.trim() || '';

export const AuthModal: React.FC<AuthModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  triggerReason = null,
}) => {
  const { t, dir } = useLanguage();
  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [otpDigits, setOtpDigits] = useState<string[]>(Array(OTP_LENGTH).fill(''));
  const [acceptConsent, setAcceptConsent] = useState(true);
  const [step, setStep] = useState<'EMAIL' | 'OTP'>('EMAIL');
  const [loading, setLoading] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const otpRefs = useRef<Array<HTMLInputElement | null>>([]);
  const googleBtnRef = useRef<HTMLDivElement | null>(null);
  const consentRef = useRef<boolean>(acceptConsent);

  useEffect(() => {
    consentRef.current = acceptConsent;
  }, [acceptConsent]);

  useEffect(() => {
    if (!isOpen || step !== 'EMAIL' || !GOOGLE_CLIENT_ID) return;
    let cancelled = false;

    const initGoogleButton = () => {
      if (cancelled || !googleBtnRef.current) return;
      const gsi = window.google?.accounts?.id;
      if (!gsi) return;
      googleBtnRef.current.innerHTML = '';
      gsi.initialize({
        client_id: GOOGLE_CLIENT_ID,
        callback: async (response: GoogleCredentialResponse) => {
          if (!response.credential) {
            setErrorMsg(t.authGoogleError);
            return;
          }
          if (!consentRef.current) {
            setErrorMsg(t.acceptConsentErr);
            return;
          }
          setLoading(true);
          setErrorMsg(null);
          try {
            const session = await authService.loginWithGoogle(response.credential, {
              acceptConsent: consentRef.current,
            });
            setStep('EMAIL');
            setOtpDigits(Array(OTP_LENGTH).fill(''));
            setFeedback(null);
            onSuccess(session);
            onClose();
          } catch (err: unknown) {
            setErrorMsg(formatErrorMessage(err) || t.authGoogleError);
          } finally {
            setLoading(false);
          }
        },
      });
      gsi.renderButton(googleBtnRef.current, {
        theme: 'outline',
        size: 'large',
        shape: 'pill',
        text: 'continue_with',
        width: 320,
      });
    };

    if (window.google?.accounts?.id) {
      initGoogleButton();
      return () => {
        cancelled = true;
      };
    }

    const existingScript = document.querySelector<HTMLScriptElement>(
      'script[src="https://accounts.google.com/gsi/client"]',
    );
    if (existingScript) {
      existingScript.addEventListener('load', initGoogleButton);
      return () => {
        cancelled = true;
        existingScript.removeEventListener('load', initGoogleButton);
      };
    }

    const script = document.createElement('script');
    script.src = 'https://accounts.google.com/gsi/client';
    script.async = true;
    script.defer = true;
    script.onload = initGoogleButton;
    document.head.appendChild(script);

    return () => {
      cancelled = true;
    };
  }, [isOpen, step, onClose, onSuccess, t.acceptConsentErr, t.authGoogleError]);

  if (!isOpen) return null;

  const reasonMessage =
    triggerReason === 'UPLOAD_RELEVE'
      ? t.authReasonUpload
      : triggerReason === 'CONFIRM_SHORTLIST'
        ? t.authReasonShortlist
        : triggerReason === 'PREINSCRIPTION'
          ? t.authReasonPreinscription
          : triggerReason === 'BOOK_SLOT'
            ? t.authReasonRdv
            : triggerReason === 'AUTH_REQUIRED'
              ? t.authReasonAuthRequired
              : t.authInfoBanner;

  const code = otpDigits.join('');

  const resetModalState = () => {
    setStep('EMAIL');
    setOtpDigits(Array(OTP_LENGTH).fill(''));
    setFeedback(null);
    setErrorMsg(null);
  };

  const handleClose = () => {
    resetModalState();
    onClose();
  };

  const fillOtpFromString = (raw: string) => {
    const clean = raw.replace(/\D/g, '').slice(0, OTP_LENGTH);
    const next = Array(OTP_LENGTH).fill('');
    for (let i = 0; i < clean.length; i += 1) {
      next[i] = clean[i];
    }
    setOtpDigits(next);
    const focusIdx = Math.min(clean.length, OTP_LENGTH - 1);
    window.requestAnimationFrame(() => otpRefs.current[focusIdx]?.focus());
  };

  const handleOtpDigitChange = (index: number, value: string) => {
    const clean = value.replace(/\D/g, '');
    if (clean.length > 1) {
      fillOtpFromString(clean);
      return;
    }
    const next = [...otpDigits];
    next[index] = clean;
    setOtpDigits(next);
    if (clean && index < OTP_LENGTH - 1) {
      otpRefs.current[index + 1]?.focus();
    }
  };

  const handleOtpKeyDown = (index: number, e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Backspace' && !otpDigits[index] && index > 0) {
      otpRefs.current[index - 1]?.focus();
    }
    if (e.key === 'ArrowLeft' && index > 0) {
      otpRefs.current[index - 1]?.focus();
    }
    if (e.key === 'ArrowRight' && index < OTP_LENGTH - 1) {
      otpRefs.current[index + 1]?.focus();
    }
  };

  const handleRequestOtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!email || !email.includes('@')) {
      setErrorMsg(t.invalidEmail);
      return;
    }
    if (!acceptConsent) {
      setErrorMsg(t.acceptConsentErr);
      return;
    }
    setLoading(true);
    setFeedback(null);
    setErrorMsg(null);
    try {
      const res = await authService.requestEmailOtp(email);
      setFeedback(t.codeSentFeedback(email, res.devOtpCode));
      setStep('OTP');
      if (res.devOtpCode) {
        fillOtpFromString(res.devOtpCode);
      } else {
        setOtpDigits(Array(OTP_LENGTH).fill(''));
        window.requestAnimationFrame(() => otpRefs.current[0]?.focus());
      }
    } catch (err: unknown) {
      setErrorMsg(formatErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  const handleVerifyOtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (code.trim().length !== OTP_LENGTH) {
      setErrorMsg(t.invalidOtpErr);
      return;
    }
    setLoading(true);
    setErrorMsg(null);
    try {
      const session = await authService.verifyEmailOtp(email, code.trim(), {
        fullName,
        acceptConsent,
      });
      resetModalState();
      onSuccess(session);
      onClose();
    } catch (err: unknown) {
      setErrorMsg(formatErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      dir={dir}
      className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5 bg-[#0F2A5F]/45 backdrop-blur-md"
      onClick={(e) => {
        if (e.target === e.currentTarget) handleClose();
      }}
    >
      <div className="bg-white rounded-3xl shadow-2xl shadow-[#0F2A5F]/25 border border-white/80 w-full max-w-3xl overflow-hidden relative animate-modal-enter grid grid-cols-1 md:grid-cols-12">
        {/* Left IIT Campus Brand Panel */}
        <div className="hidden md:flex md:col-span-5 relative flex-col justify-between p-6 text-white overflow-hidden">
          <Image
            src="/images/nau-real-campus.webp"
            alt="Campus NAU — IIT & ISB Sfax"
            fill
            sizes="360px"
            className="object-cover"
          />
          <div className="absolute inset-0 bg-gradient-to-b from-[#163F82]/92 via-[#1B4D9B]/88 to-[#0F2A5F]/95" />

          {/* Top Logo */}
          <div className="relative z-10 flex items-center justify-between">
            <Image
              src="/images/logo-iit-blanc.png"
              alt="IIT — Institut International de Technologie Sfax"
              width={210}
              height={54}
              style={{ width: 'auto', height: '54px' }}
              className="object-contain drop-shadow-xs"
            />
          </div>

          {/* Center Mascot + Value Proposition */}
          <div className="relative z-10 space-y-4 my-auto py-4">
            <div className="flex items-center gap-3">
              <div className="rounded-full bg-white/15 p-1 backdrop-blur-sm border border-white/25">
                <VisionMascot state={step === 'OTP' ? 'celebrating' : 'idle'} size="md" />
              </div>
              <div>
                <h4 className="font-extrabold text-lg leading-tight tracking-tight">
                  {t.authHeroTitle}
                </h4>
                <p className="text-xs text-blue-100/90 mt-1 leading-relaxed">
                  {t.authHeroSubtitle}
                </p>
              </div>
            </div>

            <div className="space-y-2.5 pt-2">
              <div className="flex items-start gap-2.5 text-xs text-white/95 bg-white/10 backdrop-blur-xs border border-white/15 rounded-xl px-3 py-2">
                <Sparkles className="w-4 h-4 text-[#E5AD06] flex-shrink-0 mt-0.5" />
                <span>{t.authBenefit1}</span>
              </div>
              <div className="flex items-start gap-2.5 text-xs text-white/95 bg-white/10 backdrop-blur-xs border border-white/15 rounded-xl px-3 py-2">
                <FileCheck2 className="w-4 h-4 text-[#E5AD06] flex-shrink-0 mt-0.5" />
                <span>{t.authBenefit2}</span>
              </div>
              <div className="flex items-start gap-2.5 text-xs text-white/95 bg-white/10 backdrop-blur-xs border border-white/15 rounded-xl px-3 py-2">
                <CalendarCheck2 className="w-4 h-4 text-[#E5AD06] flex-shrink-0 mt-0.5" />
                <span>{t.authBenefit3}</span>
              </div>
            </div>
          </div>

          {/* Bottom Trust Tag */}
          <div className="relative z-10 flex items-center gap-2 text-[11px] text-blue-100/85 pt-2 border-t border-white/15">
            <ShieldCheck className="w-3.5 h-3.5 text-[#E5AD06] flex-shrink-0" />
            <span>North American Private University · Sfax</span>
          </div>
        </div>

        {/* Right Interactive Auth Panel */}
        <div className="md:col-span-7 flex flex-col justify-between bg-white">
          {/* Header + Stepper */}
          <div className="px-6 pt-6 pb-4 border-b border-slate-100">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 className="font-extrabold text-[#163F82] text-xl tracking-tight">
                  {t.authTitle}
                </h3>
                <p className="text-xs text-slate-500 mt-0.5">{t.authSubtitle}</p>
              </div>
              <button
                type="button"
                onClick={handleClose}
                aria-label={t.cancel}
                className="p-2 rounded-full text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            {/* Interactive 2-Step Progress Indicator (compact cohesive group) */}
            <div className="inline-flex items-center gap-2.5 mt-4">
              <div
                className={`flex items-center gap-1.5 px-3 py-1 rounded-full text-[11px] font-bold transition-all ${
                  step === 'EMAIL'
                    ? 'bg-[#1B4D9B] text-white shadow-xs'
                    : 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                }`}
              >
                {step === 'OTP' ? (
                  <CheckCircle2 className="w-3.5 h-3.5" />
                ) : (
                  <span className="w-4 h-4 rounded-full bg-white/20 flex items-center justify-center text-[10px]">
                    1
                  </span>
                )}
                <span>{t.authStepEmail}</span>
              </div>
              <div className="h-0.5 w-10 sm:w-12 rounded-full bg-slate-200 overflow-hidden">
                <div
                  className={`h-full bg-[#1B4D9B] transition-all duration-300 ${
                    step === 'OTP' ? 'w-full' : 'w-0'
                  }`}
                />
              </div>
              <div
                className={`flex items-center gap-1.5 px-3 py-1 rounded-full text-[11px] font-bold transition-all ${
                  step === 'OTP'
                    ? 'bg-[#1B4D9B] text-white shadow-xs'
                    : 'bg-slate-100 text-slate-500'
                }`}
              >
                <span className="w-4 h-4 rounded-full bg-current/15 flex items-center justify-center text-[10px]">
                  2
                </span>
                <span>{t.authStepOtp}</span>
              </div>
            </div>
          </div>

          {/* Form Body */}
          <div className="p-6 flex-1 space-y-4">
            {/* Contextual Give-or-Keep preservation banner */}
            <div className="flex items-start gap-2.5 px-3.5 py-2.5 rounded-xl bg-[#EFF6FF]/90 border border-[#1B4D9B]/20 text-[11px] text-[#163F82] leading-relaxed">
              <Lock className="w-3.5 h-3.5 text-[#1B4D9B] flex-shrink-0 mt-0.5" />
              <span>{reasonMessage}</span>
            </div>

            {step === 'EMAIL' ? (
              <form onSubmit={handleRequestOtp} className="space-y-4">
                <div>
                  <label className="block text-[11px] font-bold text-slate-600 uppercase tracking-wide mb-1.5">
                    {t.fullNameLabel}
                  </label>
                  <div className="relative">
                    <User className="w-4 h-4 text-slate-400 absolute start-3.5 top-3" />
                    <input
                      type="text"
                      value={fullName}
                      onChange={(e) => setFullName(e.target.value)}
                      placeholder={t.fullNamePlaceholder}
                      className="w-full ps-10 pe-3.5 py-2.5 bg-slate-50/70 border border-slate-200 rounded-xl text-sm focus:bg-white focus:outline-hidden focus:ring-4 focus:ring-[#1B4D9B]/10 focus:border-[#1B4D9B] transition-all text-[#0F172A]"
                    />
                  </div>
                </div>

                <div>
                  <label className="block text-[11px] font-bold text-slate-600 uppercase tracking-wide mb-1.5">
                    {t.emailLabel}
                  </label>
                  <div className="relative">
                    <Mail className="w-4 h-4 text-slate-400 absolute start-3.5 top-3" />
                    <input
                      type="email"
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      placeholder={t.emailPlaceholder}
                      className="w-full ps-10 pe-3.5 py-2.5 bg-slate-50/70 border border-slate-200 rounded-xl text-sm focus:bg-white focus:outline-hidden focus:ring-4 focus:ring-[#1B4D9B]/10 focus:border-[#1B4D9B] transition-all text-[#0F172A]"
                      required
                      autoFocus
                    />
                  </div>
                  <p className="text-[11px] text-slate-400 mt-1.5">{t.authEmailHint}</p>
                </div>

                <label className="flex items-start gap-2.5 p-3 rounded-xl bg-slate-50/80 border border-slate-200/80 hover:border-[#1B4D9B]/30 transition-colors">
                  <input
                    type="checkbox"
                    checked={acceptConsent}
                    onChange={(e) => setAcceptConsent(e.target.checked)}
                    className="mt-0.5 w-4 h-4 rounded border-slate-300 text-[#1B4D9B] focus:ring-[#1B4D9B]"
                  />
                  <span className="text-[11px] text-slate-600 leading-relaxed">
                    {t.consentText}
                  </span>
                </label>

                {errorMsg && (
                  <p className="text-xs text-red-600 bg-red-50 border border-red-200 rounded-xl px-3 py-2 font-medium">
                    {errorMsg}
                  </p>
                )}

                <button
                  type="submit"
                  disabled={loading}
                  className="w-full py-3 bg-[#1B4D9B] hover:bg-[#163F82] text-white font-bold rounded-full shadow-md shadow-[#1B4D9B]/20 flex items-center justify-center gap-2 transition-all text-sm disabled:opacity-60"
                >
                  <span>{loading ? t.sendingOtp : t.sendOtpBtn}</span>
                  <ArrowRight className="w-4 h-4" />
                </button>

                {/* Google OAuth 2.0 Section */}
                <div className="pt-1 space-y-2.5">
                  <div className="flex items-center gap-3 text-[11px] text-slate-400">
                    <span className="h-px flex-1 bg-slate-200" />
                    <span className="uppercase tracking-wider font-semibold">
                      {t.authOrDivider}
                    </span>
                    <span className="h-px flex-1 bg-slate-200" />
                  </div>

                  {GOOGLE_CLIENT_ID ? (
                    <div className="flex justify-center" ref={googleBtnRef} />
                  ) : (
                    <div className="space-y-1">
                      <button
                        type="button"
                        disabled
                        title={t.authGoogleConfigHint}
                        className="w-full py-2.5 px-4 rounded-full border border-slate-200 bg-slate-50 text-slate-400 text-xs font-semibold flex items-center justify-center gap-2 cursor-not-allowed"
                      >
                        <ShieldCheck className="w-3.5 h-3.5" />
                        <span>{t.authGoogleBtn}</span>
                      </button>
                      <p className="text-[10px] text-slate-400 text-center">
                        {t.authGoogleConfigHint}
                      </p>
                    </div>
                  )}
                </div>
              </form>
            ) : (
              <form onSubmit={handleVerifyOtp} className="space-y-5">
                <div className="p-3.5 rounded-2xl bg-[#EFF6FF]/90 border border-[#1B4D9B]/20 text-xs text-[#163F82] flex items-center gap-2.5">
                  <Mail className="w-4 h-4 text-[#1B4D9B] flex-shrink-0" />
                  <div className="min-w-0">
                    <span>{t.otpSentTo} </span>
                    <strong className="font-bold break-all">{email}</strong>
                  </div>
                </div>

                <div>
                  <label className="block text-[11px] font-bold text-slate-600 uppercase tracking-wide mb-2.5 text-center">
                    {t.otpLabel}
                  </label>
                  <div
                    dir="ltr"
                    className="flex items-center justify-center gap-2 sm:gap-2.5"
                    onPaste={(e) => {
                      e.preventDefault();
                      fillOtpFromString(e.clipboardData.getData('text'));
                    }}
                  >
                    {otpDigits.map((digit, idx) => (
                      <input
                        key={idx}
                        ref={(el) => {
                          otpRefs.current[idx] = el;
                        }}
                        type="text"
                        inputMode="numeric"
                        maxLength={1}
                        value={digit}
                        onChange={(e) => handleOtpDigitChange(idx, e.target.value)}
                        onKeyDown={(e) => handleOtpKeyDown(idx, e)}
                        aria-label={`Digit ${idx + 1}`}
                        className="w-10 h-12 sm:w-12 sm:h-14 text-center font-mono text-xl font-extrabold rounded-2xl border-2 border-slate-200 bg-slate-50/70 text-[#163F82] focus:bg-white focus:border-[#1B4D9B] focus:ring-4 focus:ring-[#1B4D9B]/15 focus:outline-hidden transition-all"
                      />
                    ))}
                  </div>
                </div>

                {feedback && (
                  <p className="text-xs text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-xl px-3 py-2 font-medium text-center">
                    {feedback}
                  </p>
                )}

                {errorMsg && (
                  <p className="text-xs text-red-600 bg-red-50 border border-red-200 rounded-xl px-3 py-2 font-medium text-center">
                    {errorMsg}
                  </p>
                )}

                <button
                  type="submit"
                  disabled={loading || code.length !== OTP_LENGTH}
                  className="w-full py-3 bg-[#E5AD06] hover:bg-[#D19B00] text-[#0F172A] font-extrabold rounded-full shadow-md shadow-[#E5AD06]/25 flex items-center justify-center gap-2 transition-all text-sm disabled:opacity-50"
                >
                  <span>{loading ? t.verifyingOtp : t.verifyOtpBtn}</span>
                  <ArrowRight className="w-4 h-4" />
                </button>

                <button
                  type="button"
                  onClick={() => {
                    setStep('EMAIL');
                    setOtpDigits(Array(OTP_LENGTH).fill(''));
                    setErrorMsg(null);
                  }}
                  className="w-full py-1.5 text-xs text-slate-500 hover:text-[#1B4D9B] font-semibold flex items-center justify-center gap-1.5 transition-colors"
                >
                  <ArrowLeft className="w-3.5 h-3.5" />
                  <span>{t.changeEmail}</span>
                </button>
              </form>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
