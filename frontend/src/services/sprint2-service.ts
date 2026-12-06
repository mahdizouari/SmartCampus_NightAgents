import { apiClient } from '@/lib/api-client';
import {
  AppointmentSlotItem,
  PreinscriptionPrefill,
  QcmDifficulty,
  QcmOptionKey,
  QcmQuestionPublic,
  QcmSessionResponse,
  SchoolCodeLower,
} from '@/types';

const DEMO_QCM_QUESTIONS: QcmQuestionPublic[] = [
  {
    id: 'demo-q1',
    school_code: 'iit',
    filiere: 'engineering',
    track_category: 'logical_reasoning',
    difficulty: 'medium',
    question_text:
      'Une suite suit la règle u(n+1) = 2*u(n) + 1 avec u(0) = 1. Quelle est la valeur de u(3) ?',
    options: { A: '11', B: '15', C: '13', D: '17' },
  },
  {
    id: 'demo-q2',
    school_code: 'iit',
    filiere: 'engineering',
    track_category: 'domain_prerequisites',
    difficulty: 'medium',
    question_text:
      'Quelle structure de données garantit un accès FIFO (First-In, First-Out) en O(1) ?',
    options: { A: 'Pile (Stack)', B: 'File (Queue)', C: 'Arbre binaire', D: 'Tas (Heap)' },
  },
  {
    id: 'demo-q3',
    school_code: 'iit',
    filiere: 'engineering',
    track_category: 'domain_prerequisites',
    difficulty: 'hard',
    question_text:
      'En SQL relationnel, quelle clause permet de filtrer des groupes après un GROUP BY ?',
    options: { A: 'WHERE', B: 'HAVING', C: 'ORDER BY', D: 'DISTINCT' },
  },
  {
    id: 'demo-q4',
    school_code: 'iit',
    filiere: 'engineering',
    track_category: 'academic_motivation',
    difficulty: 'easy',
    question_text:
      'Quel aspect caractérise le mieux un projet de fin d’études en ingénierie à l’IIT ?',
    options: {
      A: 'Application concrète en entreprise ou recherche appliquée',
      B: 'Uniquement de la théorie sans livrable',
      C: 'Absence de soutenance',
      D: 'Travail individuel sans encadrement',
    },
  },
  {
    id: 'demo-q5',
    school_code: 'iit',
    filiere: 'engineering',
    track_category: 'logical_reasoning',
    difficulty: 'medium',
    question_text: 'Quelle est la complexité temporelle moyenne d’une recherche binaire ?',
    options: { A: 'O(n)', B: 'O(log n)', C: 'O(n log n)', D: 'O(1)' },
  },
];

class Sprint2Service {
  private demoQcmAnswers: Record<string, QcmOptionKey> = {};

  public async getPreinscriptionPrefill(): Promise<{
    data: PreinscriptionPrefill;
    isDemo: boolean;
  }> {
    try {
      const data = await apiClient.get<PreinscriptionPrefill>('/preinscriptions/prefill');
      return { data, isDemo: false };
    } catch {
      return {
        isDemo: true,
        data: {
          candidate_id: 'demo-candidate',
          bac_section: 'Mathématiques',
          diploma_stage: 'BAC',
          general_average: 15.25,
          verification_status: 'CONFIRMED_BY_STUDENT',
          eligibility_status: 'ELIGIBLE',
          key_subject_grades: [
            {
              diploma_stage: 'BAC',
              subject_name: 'Mathématiques',
              grade_value: 16.5,
              grade_scale: 20,
              coefficient: 4,
              entry_source: 'VLM_CONFIRMED',
              confidence_score: 0.96,
            },
            {
              diploma_stage: 'BAC',
              subject_name: 'Sciences Physiques',
              grade_value: 15.0,
              grade_scale: 20,
              coefficient: 4,
              entry_source: 'VLM_CONFIRMED',
              confidence_score: 0.94,
            },
            {
              diploma_stage: 'BAC',
              subject_name: 'Informatique',
              grade_value: 17.0,
              grade_scale: 20,
              coefficient: 1.5,
              entry_source: 'VLM_CONFIRMED',
              confidence_score: 0.95,
            },
          ],
          top_eligible_programs: [
            {
              rank: 1,
              program_id: '00000000-0000-0000-0000-000000000001',
              program_code: 'IIT-ING-GLID',
              program_title: 'Génie Logiciel et Informatique Décisionnelle (GLID)',
              school_code: 'iit',
              degree_level: 'ingenieur',
              degree_title: "Cycle d'Ingénieur",
              duration_years: 3,
              eligibility_verdict: 'ELIGIBLE',
              compatibility_score: 91.5,
              score_breakdown: [],
              subject_matches: [],
              explanation: 'Pré-évaluation indicative basée sur les notes VLM confirmées.',
              source_document: 'Brochure Officielle IIT',
            },
          ],
        },
      };
    }
  }

  public async submitPreinscription(
    programId: string,
    schoolCode: SchoolCodeLower,
  ): Promise<{ id: string; status: string; isDemo: boolean }> {
    try {
      const res = await apiClient.post<{ id: string; status: string }>('/preinscriptions', {
        program_id: programId,
        school_code: schoolCode,
      });
      return { ...res, isDemo: false };
    } catch {
      return { id: `demo-preinsc-${Date.now()}`, status: 'PREINSCRIBED', isDemo: true };
    }
  }

  public async startQcmSession(
    schoolCode: SchoolCodeLower = 'iit',
    questionCount = 5,
  ): Promise<{ session: QcmSessionResponse; isDemo: boolean }> {
    try {
      const session = await apiClient.post<QcmSessionResponse>('/qcm/sessions/start', {
        school_code: schoolCode,
        question_count: questionCount,
      });
      return { session, isDemo: false };
    } catch {
      this.demoQcmAnswers = {};
      return {
        isDemo: true,
        session: {
          session_id: 'demo-qcm-session',
          candidate_id: 'demo-candidate',
          dossier_id: 'demo-dossier',
          preinscription_id: 'demo-preinsc',
          school_code: schoolCode,
          status: 'IN_PROGRESS',
          total_questions: DEMO_QCM_QUESTIONS.length,
          answered_count: 0,
          current_difficulty: 'medium',
          current_question: DEMO_QCM_QUESTIONS[0],
          asked_questions: [DEMO_QCM_QUESTIONS[0]],
          answered_question_ids: [],
          started_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
          candidate_status: 'PREINSCRIBED',
          hitl_notice:
            "Le QCM éclaire l'entretien : seul le Responsable NAU humain décide de l'admission.",
        },
      };
    }
  }

  public async answerQcmQuestion(
    sessionId: string,
    questionId: string,
    selectedOption: QcmOptionKey,
  ): Promise<{ session: QcmSessionResponse; isDemo: boolean }> {
    if (!sessionId.startsWith('demo-')) {
      const session = await apiClient.post<QcmSessionResponse>(
        `/qcm/sessions/${sessionId}/answer`,
        { question_id: questionId, selected_option: selectedOption },
      );
      return { session, isDemo: false };
    }

    this.demoQcmAnswers[questionId] = selectedOption;
    const answeredIds = Object.keys(this.demoQcmAnswers);
    const nextIdx = answeredIds.length;
    const nextQ = DEMO_QCM_QUESTIONS[nextIdx] ?? null;
    const nextDiff: QcmDifficulty = nextQ?.difficulty ?? 'medium';
    return {
      isDemo: true,
      session: {
        session_id: sessionId,
        candidate_id: 'demo-candidate',
        dossier_id: 'demo-dossier',
        preinscription_id: 'demo-preinsc',
        school_code: 'iit',
        status: 'IN_PROGRESS',
        total_questions: DEMO_QCM_QUESTIONS.length,
        answered_count: answeredIds.length,
        current_difficulty: nextDiff,
        current_question: nextQ,
        asked_questions: DEMO_QCM_QUESTIONS.slice(0, nextIdx + (nextQ ? 1 : 0)),
        answered_question_ids: answeredIds,
        started_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        candidate_status: 'PREINSCRIBED',
        hitl_notice:
          "Le QCM éclaire l'entretien : seul le Responsable NAU humain décide de l'admission.",
      },
    };
  }

  public async submitQcmSession(
    sessionId: string,
  ): Promise<{ session: QcmSessionResponse; isDemo: boolean }> {
    if (!sessionId.startsWith('demo-')) {
      const session = await apiClient.post<QcmSessionResponse>(
        `/qcm/sessions/${sessionId}/submit`,
        {},
      );
      return { session, isDemo: false };
    }
    return {
      isDemo: true,
      session: {
        session_id: sessionId,
        candidate_id: 'demo-candidate',
        dossier_id: 'demo-dossier',
        preinscription_id: 'demo-preinsc',
        school_code: 'iit',
        status: 'SUBMITTED',
        total_questions: DEMO_QCM_QUESTIONS.length,
        answered_count: DEMO_QCM_QUESTIONS.length,
        current_difficulty: 'medium',
        current_question: null,
        asked_questions: DEMO_QCM_QUESTIONS,
        answered_question_ids: DEMO_QCM_QUESTIONS.map((q) => q.id),
        started_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        submitted_at: new Date().toISOString(),
        score_pct: 80,
        candidate_status: 'QCM_DONE',
        hitl_notice:
          "Résultat enregistré (mode démo). La décision finale appartient exclusivement au NAU Responsable humain.",
      },
    };
  }

  public async listAvailableSlots(
    schoolCode?: SchoolCodeLower,
  ): Promise<{ items: AppointmentSlotItem[]; isDemo: boolean }> {
    try {
      const qs = schoolCode ? `?school_code=${schoolCode}&limit=8` : '?limit=8';
      const res = await apiClient.get<{ items: AppointmentSlotItem[] }>(
        `/appointments/slots${qs}`,
      );
      return { items: res.items, isDemo: false };
    } catch {
      return {
        isDemo: true,
        items: [
          {
            id: 'demo-slot-1',
            school_code: schoolCode || 'iit',
            responsable_id: 'demo-resp',
            start_time: '2026-12-10T10:00:00Z',
            end_time: '2026-12-10T10:30:00Z',
            room_or_link: 'Salle B204 — Campus Sfax',
            status: 'FREE',
          },
          {
            id: 'demo-slot-2',
            school_code: schoolCode || 'iit',
            responsable_id: 'demo-resp',
            start_time: '2026-12-11T14:30:00Z',
            end_time: '2026-12-11T15:00:00Z',
            room_or_link: 'Visio Google Meet NAU',
            status: 'FREE',
          },
        ],
      };
    }
  }

  public async bookInterviewSlot(
    slotId: string,
  ): Promise<{ id: string; state: string; isDemo: boolean }> {
    if (!slotId.startsWith('demo-')) {
      const res = await apiClient.post<{ id: string; state: string }>('/appointments/book', {
        slot_id: slotId,
      });
      return { ...res, isDemo: false };
    }
    return { id: `demo-appt-${Date.now()}`, state: 'BOOKED', isDemo: true };
  }
}

export const sprint2Service = new Sprint2Service();
