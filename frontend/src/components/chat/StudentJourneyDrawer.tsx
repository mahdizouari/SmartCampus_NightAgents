'use client';

import React, { useEffect, useState } from 'react';
import {
  AlertTriangle,
  Calendar,
  CheckCircle2,
  ClipboardCheck,
  FileUp,
  Loader2,
  Sparkles,
  X,
} from 'lucide-react';
import { documentService } from '@/services/document-service';
import { sprint2Service } from '@/services/sprint2-service';
import {
  AppointmentSlotItem,
  PreinscriptionPrefill,
  QcmOptionKey,
  QcmSessionResponse,
  SchoolCodeLower,
  TranscriptSyncSummary,
} from '@/types';

export type StudentJourneyTab = 'prefill' | 'qcm' | 'rdv';

interface StudentJourneyDrawerProps {
  open: boolean;
  initialTab?: StudentJourneyTab;
  isAnonymous: boolean;
  onRequireAuth: () => void;
  onClose: () => void;
}

export const StudentJourneyDrawer: React.FC<StudentJourneyDrawerProps> = ({
  open,
  initialTab = 'prefill',
  isAnonymous,
  onRequireAuth,
  onClose,
}) => {
  const [activeTab, setActiveTab] = useState<StudentJourneyTab>(initialTab);
  const [isDemo, setIsDemo] = useState(false);

  // Tab 1: VLM + Prefill + Preinscription
  const [prefill, setPrefill] = useState<PreinscriptionPrefill | null>(null);
  const [syncSummary, setSyncSummary] = useState<TranscriptSyncSummary | null>(null);
  const [loadingPrefill, setLoadingPrefill] = useState(false);
  const [uploadingFile, setUploadingFile] = useState(false);
  const [submittedPreinsc, setSubmittedPreinsc] = useState<string | null>(null);

  // Tab 2: Interactive QCM
  const [qcmSchool, setQcmSchool] = useState<SchoolCodeLower>('iit');
  const [qcmSession, setQcmSession] = useState<QcmSessionResponse | null>(null);
  const [qcmLoading, setQcmLoading] = useState(false);

  // Tab 3: Interview Slot Booking
  const [slots, setSlots] = useState<AppointmentSlotItem[]>([]);
  const [slotsLoading, setSlotsLoading] = useState(false);
  const [bookedRef, setBookedRef] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    let ignore = false;
    if (activeTab === 'prefill' && !prefill) {
      Promise.resolve()
        .then(() => {
          if (!ignore) setLoadingPrefill(true);
          return sprint2Service.getPreinscriptionPrefill();
        })
        .then((res) => {
          if (!ignore) {
            setPrefill(res.data);
            setIsDemo(res.isDemo);
          }
        })
        .finally(() => {
          if (!ignore) setLoadingPrefill(false);
        });
    } else if (activeTab === 'rdv' && slots.length === 0) {
      Promise.resolve()
        .then(() => {
          if (!ignore) setSlotsLoading(true);
          return sprint2Service.listAvailableSlots(qcmSchool);
        })
        .then((res) => {
          if (!ignore) {
            setSlots(res.items);
            setIsDemo(res.isDemo);
          }
        })
        .finally(() => {
          if (!ignore) setSlotsLoading(false);
        });
    }
    return () => {
      ignore = true;
    };
  }, [open, activeTab, prefill, slots.length, qcmSchool]);

  if (!open) return null;

  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if (isAnonymous) {
      onRequireAuth();
      return;
    }
    setUploadingFile(true);
    try {
      const summary = await documentService.extractAndSyncTranscript(file, {
        confirmedByStudent: true,
      });
      setSyncSummary(summary);
      if (summary.preinscription_prefill) {
        setPrefill(summary.preinscription_prefill);
      } else {
        const res = await sprint2Service.getPreinscriptionPrefill();
        setPrefill(res.data);
        setIsDemo(res.isDemo);
      }
    } catch {
      const res = await sprint2Service.getPreinscriptionPrefill();
      setPrefill(res.data);
      setIsDemo(true);
    } finally {
      setUploadingFile(false);
    }
  };

  const handleSubmitPreinscription = async (programId: string, schoolCode: SchoolCodeLower) => {
    if (isAnonymous) {
      onRequireAuth();
      return;
    }
    setLoadingPrefill(true);
    try {
      const res = await sprint2Service.submitPreinscription(programId, schoolCode);
      setSubmittedPreinsc(res.id);
      setIsDemo(res.isDemo);
    } finally {
      setLoadingPrefill(false);
    }
  };

  const handleStartQcm = async () => {
    setQcmLoading(true);
    try {
      const res = await sprint2Service.startQcmSession(qcmSchool, 5);
      setQcmSession(res.session);
      setIsDemo(res.isDemo);
    } finally {
      setQcmLoading(false);
    }
  };

  const handleAnswerQcm = async (opt: QcmOptionKey) => {
    if (!qcmSession?.current_question) return;
    setQcmLoading(true);
    try {
      const res = await sprint2Service.answerQcmQuestion(
        qcmSession.session_id,
        qcmSession.current_question.id,
        opt,
      );
      setQcmSession(res.session);
    } finally {
      setQcmLoading(false);
    }
  };

  const handleSubmitQcm = async () => {
    if (!qcmSession) return;
    setQcmLoading(true);
    try {
      const res = await sprint2Service.submitQcmSession(qcmSession.session_id);
      setQcmSession(res.session);
    } finally {
      setQcmLoading(false);
    }
  };

  const handleBookSlot = async (slotId: string) => {
    if (isAnonymous) {
      onRequireAuth();
      return;
    }
    setSlotsLoading(true);
    try {
      const res = await sprint2Service.bookInterviewSlot(slotId);
      setBookedRef(res.id);
      setIsDemo(res.isDemo);
    } finally {
      setSlotsLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
      <div className="bg-white rounded-3xl shadow-2xl border border-slate-200 max-w-2xl w-full max-h-[88vh] flex flex-col overflow-hidden">
        <div className="px-6 py-4 border-b border-slate-100 flex items-center justify-between bg-[#F8FAFC]">
          <div className="flex items-center gap-2.5">
            <Sparkles className="w-5 h-5 text-[#1B4D9B]" />
            <div>
              <h3 className="text-sm font-bold text-[#0F172A]">
                Parcours Candidat — VLM, QCM &amp; Entretien
              </h3>
              <p className="text-[11px] text-slate-500">
                {isDemo
                  ? 'Mode démo hors-ligne actif (données indicatives)'
                  : 'Connecté en direct au backend SmartCampus'}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-xl text-slate-500 hover:bg-slate-200/60"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="px-6 pt-3 flex gap-2 border-b border-slate-100 text-xs font-semibold">
          {(
            [
              { id: 'prefill', label: '1. Relevé VLM & Préinscription', icon: FileUp },
              { id: 'qcm', label: '2. QCM Adaptatif', icon: ClipboardCheck },
              { id: 'rdv', label: '3. Créneau Entretien', icon: Calendar },
            ] as const
          ).map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => setActiveTab(id)}
              className={`pb-2.5 px-3 border-b-2 flex items-center gap-1.5 transition-colors ${
                activeTab === id
                  ? 'border-[#1B4D9B] text-[#1B4D9B]'
                  : 'border-transparent text-slate-500 hover:text-slate-800'
              }`}
            >
              <Icon className="w-3.5 h-3.5" />
              <span>{label}</span>
            </button>
          ))}
        </div>

        <div className="p-6 overflow-y-auto space-y-4 text-xs">
          {activeTab === 'prefill' && (
            <div className="space-y-4">
              <div className="p-4 rounded-2xl border border-dashed border-blue-300 bg-blue-50/50 flex flex-wrap items-center justify-between gap-3">
                <div>
                  <p className="font-bold text-[#163F82]">
                    Téléverser votre relevé (Bac ou Universitaire L1–L3 / Prépa)
                  </p>
                  <p className="text-slate-600 mt-0.5">
                    Extraction VLM automatique et pré-remplissage SA-79 / SA-82 sans ressaisie.
                  </p>
                </div>
                <label className="px-4 py-2 bg-[#1B4D9B] hover:bg-[#163F82] text-white font-semibold rounded-full cursor-pointer inline-flex items-center gap-1.5">
                  {uploadingFile ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <FileUp className="w-3.5 h-3.5" />
                  )}
                  <span>{uploadingFile ? 'Extraction...' : 'Importer PDF / Image'}</span>
                  <input
                    type="file"
                    accept=".pdf,image/png,image/jpeg,image/webp"
                    onChange={handleFileUpload}
                    className="hidden"
                  />
                </label>
              </div>

              {syncSummary?.verification_status === 'MISMATCH_RH' && (
                <div className="p-3 rounded-xl bg-amber-50 border border-amber-200 text-amber-900 flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4 text-amber-600 flex-shrink-0" />
                  <span>
                    Écart détecté (<strong>MISMATCH_RH</strong>) : le dossier reste éligible à une
                    vérification humaine par le NAU Responsable (aucun rejet automatique).
                  </span>
                </div>
              )}

              {loadingPrefill ? (
                <div className="flex items-center gap-2 text-slate-500 py-4">
                  <Loader2 className="w-4 h-4 animate-spin" />
                  <span>Chargement du pré-remplissage...</span>
                </div>
              ) : (
                prefill && (
                  <div className="space-y-3">
                    <div className="grid grid-cols-3 gap-2.5">
                      <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
                        <span className="text-[10px] uppercase text-slate-500 font-bold block">
                          Niveau / Section
                        </span>
                        <span className="font-bold text-slate-900">
                          {prefill.diploma_stage || 'BAC'} · {prefill.bac_section || '—'}
                        </span>
                      </div>
                      <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
                        <span className="text-[10px] uppercase text-slate-500 font-bold block">
                          Moyenne Extraite
                        </span>
                        <span className="font-bold text-slate-900">
                          {prefill.general_average ?? '—'} / 20
                        </span>
                      </div>
                      <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
                        <span className="text-[10px] uppercase text-slate-500 font-bold block">
                          Pré-évaluation SA-79
                        </span>
                        <span className="font-bold text-emerald-700">
                          {prefill.eligibility_status}
                        </span>
                      </div>
                    </div>

                    {prefill.top_eligible_programs.length > 0 && (
                      <div className="space-y-2">
                        <p className="font-bold text-slate-700">
                          Filières admissibles pré-remplies :
                        </p>
                        {prefill.top_eligible_programs.slice(0, 3).map((prog) => (
                          <div
                            key={prog.program_code}
                            className="p-3 rounded-xl border border-slate-200 flex items-center justify-between gap-3"
                          >
                            <div>
                              <p className="font-bold text-slate-900">
                                {prog.program_title} ({prog.school_code.toUpperCase()})
                              </p>
                              <p className="text-slate-500">
                                Compatibilité : {prog.compatibility_score.toFixed(1)}/100
                              </p>
                            </div>
                            <button
                              type="button"
                              onClick={() =>
                                void handleSubmitPreinscription(prog.program_id, prog.school_code)
                              }
                              className="px-3.5 py-1.5 rounded-full bg-emerald-600 hover:bg-emerald-700 text-white font-semibold"
                            >
                              Préinscrire
                            </button>
                          </div>
                        ))}
                      </div>
                    )}

                    {submittedPreinsc && (
                      <div className="p-3 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-900 flex items-center gap-2">
                        <CheckCircle2 className="w-4 h-4 text-emerald-600" />
                        <span>
                          Préinscription enregistrée (réf. <code>{submittedPreinsc}</code>). Passez
                          au QCM adaptatif !
                        </span>
                      </div>
                    )}
                  </div>
                )
              )}
            </div>
          )}

          {activeTab === 'qcm' && (
            <div className="space-y-4">
              {!qcmSession ? (
                <div className="p-4 rounded-2xl bg-slate-50 border border-slate-200 space-y-3">
                  <p className="font-bold text-slate-900">
                    Entretien QCM Adaptatif (5 questions — SA-87)
                  </p>
                  <p className="text-slate-600">
                    La difficulté s&apos;adapte automatiquement selon vos réponses. Ce QCM prépare
                    votre fiche de synthèse sans décider de l&apos;admission (HITL).
                  </p>
                  <div className="flex items-center gap-3">
                    <select
                      value={qcmSchool}
                      onChange={(e) => setQcmSchool(e.target.value as SchoolCodeLower)}
                      className="px-3 py-1.5 rounded-xl border border-slate-300 bg-white font-semibold"
                    >
                      <option value="iit">IIT</option>
                      <option value="isb">ISB</option>
                      <option value="isa">ISA</option>
                    </select>
                    <button
                      type="button"
                      disabled={qcmLoading}
                      onClick={() => void handleStartQcm()}
                      className="px-4 py-2 rounded-full bg-[#1B4D9B] hover:bg-[#163F82] text-white font-semibold"
                    >
                      {qcmLoading ? 'Démarrage...' : 'Démarrer le QCM'}
                    </button>
                  </div>
                </div>
              ) : qcmSession.status === 'SUBMITTED' ? (
                <div className="p-4 rounded-2xl bg-emerald-50 border border-emerald-200 space-y-2">
                  <div className="flex items-center gap-2 font-bold text-emerald-900">
                    <CheckCircle2 className="w-4 h-4 text-emerald-600" />
                    <span>QCM terminé — Score : {qcmSession.score_pct ?? 80}%</span>
                  </div>
                  <p className="text-emerald-800">{qcmSession.hitl_notice}</p>
                  <button
                    type="button"
                    onClick={() => setActiveTab('rdv')}
                    className="px-4 py-1.5 rounded-full bg-[#1B4D9B] text-white font-semibold"
                  >
                    Choisir un créneau d&apos;entretien
                  </button>
                </div>
              ) : qcmSession.current_question ? (
                <div className="space-y-3">
                  <div className="flex items-center justify-between text-slate-600 font-semibold">
                    <span>
                      Question {qcmSession.answered_count + 1} / {qcmSession.total_questions}
                    </span>
                    <span className="px-2.5 py-0.5 rounded-full bg-blue-50 text-[#1B4D9B] uppercase text-[10px]">
                      Difficulté : {qcmSession.current_difficulty}
                    </span>
                  </div>
                  <p className="font-bold text-slate-900 text-sm">
                    {qcmSession.current_question.question_text}
                  </p>
                  <div className="space-y-2">
                    {(['A', 'B', 'C', 'D'] as QcmOptionKey[]).map((key) => (
                      <button
                        key={key}
                        type="button"
                        disabled={qcmLoading}
                        onClick={() => void handleAnswerQcm(key)}
                        className="w-full text-left p-3 rounded-xl border border-slate-200 hover:border-[#1B4D9B] hover:bg-blue-50/50 transition-colors flex items-center gap-2.5"
                      >
                        <span className="w-6 h-6 rounded-full bg-slate-100 font-bold flex items-center justify-center text-[#163F82]">
                          {key}
                        </span>
                        <span>{qcmSession.current_question?.options[key]}</span>
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="p-4 rounded-2xl bg-blue-50 border border-blue-200 flex items-center justify-between">
                  <span className="font-semibold text-[#163F82]">
                    Toutes les questions ont été répondues ({qcmSession.answered_count}/
                    {qcmSession.total_questions}).
                  </span>
                  <button
                    type="button"
                    disabled={qcmLoading}
                    onClick={() => void handleSubmitQcm()}
                    className="px-4 py-2 rounded-full bg-emerald-600 hover:bg-emerald-700 text-white font-semibold"
                  >
                    {qcmLoading ? 'Envoi...' : 'Soumettre le QCM'}
                  </button>
                </div>
              )}
            </div>
          )}

          {activeTab === 'rdv' && (
            <div className="space-y-3">
              {slotsLoading ? (
                <div className="flex items-center gap-2 text-slate-500 py-4">
                  <Loader2 className="w-4 h-4 animate-spin" />
                  <span>Chargement des créneaux disponibles...</span>
                </div>
              ) : bookedRef ? (
                <div className="p-4 rounded-2xl bg-emerald-50 border border-emerald-200 text-emerald-900 flex items-center gap-2">
                  <CheckCircle2 className="w-4 h-4 text-emerald-600" />
                  <span>
                    Rendez-vous confirmé (réf. <code>{bookedRef}</code>). La décision finale
                    appartient exclusivement au NAU Responsable humain.
                  </span>
                </div>
              ) : (
                slots.map((slot) => (
                  <div
                    key={slot.id}
                    className="p-3.5 rounded-xl border border-slate-200 flex items-center justify-between gap-3"
                  >
                    <div>
                      <p className="font-bold text-slate-900">
                        [{slot.school_code.toUpperCase()}] {slot.start_time.slice(0, 16).replace('T', ' ')}
                      </p>
                      <p className="text-slate-500">{slot.room_or_link || 'Campus NAU Sfax'}</p>
                    </div>
                    <button
                      type="button"
                      onClick={() => void handleBookSlot(slot.id)}
                      className="px-3.5 py-1.5 rounded-full bg-[#1B4D9B] hover:bg-[#163F82] text-white font-semibold"
                    >
                      Réserver
                    </button>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
