/**
 * SmartCampus AI — Core Type Definitions
 * Aligned with Visitor -> Candidate + Responsable actor model and Architecture v3.
 */

export type SchoolCode = 'IIT' | 'ISB' | 'ISA';
export type SchoolCodeLower = 'iit' | 'isb' | 'isa';

/**
 * Official Candidate Status Lifecycle (v3 §3 & data_model.md)
 */
export type CandidateStatus =
  | 'ANONYMOUS'
  | 'PROFILING'
  | 'ELIGIBLE'
  | 'INELIGIBLE'
  | 'ORIENTED'
  | 'AUTHENTICATED'
  | 'PREINSCRIBED'
  | 'QCM_DONE'
  | 'SCHEDULED'
  | 'INTERVIEWED'
  | 'ADMITTED'
  | 'WAITLIST'
  | 'REJECTED'
  | 'DORMANT'
  | 'ESCALATED'
  | 'WITHDRAWN';

/**
 * Official Appointment State Machine (v3 §3, data_model.md & SA-3)
 * Lifecycle: AWAITING_SLOT → INVITED → BOOKED → REMINDED → ATTENDED
 * Exceptions: CANCELLED, NO_SHOW, ESCALATED, WITHDRAWN
 */
export type AppointmentStatus =
  | 'AWAITING_SLOT'
  | 'INVITED'
  | 'BOOKED'
  | 'REMINDED'
  | 'ATTENDED'
  | 'CANCELLED'
  | 'NO_SHOW'
  | 'ESCALATED'
  | 'WITHDRAWN';

/**
 * Human decision choices — only the NAU Responsable can decide.
 */
export type HumanDecision = 'ADMITTED' | 'WAITLIST' | 'REJECTED';

/**
 * Simplified Post-Review Actor Model:
 * - VISITOR: Unauthenticated prospective student, graduate, or parent/relative (7-day session)
 * - CANDIDATE: Authenticated applicant after OTP/OAuth + automatic session merge
 * - RESPONSABLE: School academic supervisor, interviewer, HITL decision-maker & DB/corpus manager
 */
export type ActorStage = 'VISITOR' | 'CANDIDATE' | 'RESPONSABLE';
export type UserRole = ActorStage;

export interface UserSession {
  id: string;
  sessionId?: string;
  candidateId?: string;
  email?: string;
  fullName?: string;
  role: UserRole;
  actorStage?: ActorStage;
  school?: SchoolCode;
  status?: CandidateStatus;
  isAnonymous: boolean;
  consentGranted?: boolean;
  sessionMerged?: boolean;
  turnsMerged?: number;
  token?: string;
}

/**
 * VLM Transcript Extraction Summary (VISION 1.4_Reader — Bonus-1 & Bonus-2)
 */
export interface ExtractedGradeItem {
  id?: string;
  subject_name: string;
  grade_value: number;
  grade_scale: number;
  coefficient?: number | null;
  confidence_score?: number | null;
  needs_confirmation: boolean;
}

export interface PreinscriptionPrefillGrade {
  diploma_stage: string;
  subject_name: string;
  grade_value: number;
  grade_scale: number;
  coefficient?: number | null;
  entry_source: 'VLM_CONFIRMED' | 'RH_CORRECTED';
  confidence_score?: number | null;
}

export interface EligibilityScoreBreakdown {
  criterion:
    | 'subject_alignment'
    | 'general_average'
    | 'domain_interests'
    | 'eligibility_alignment';
  weight: number;
  raw_score: number;
  weighted_points: number;
  detail: string;
}

export interface EligibilitySubjectMatch {
  subject_name: string;
  normalized_subject: string;
  grade_out_of_20: number;
  effective_weight: number;
  relevant_to_program: boolean;
}

export interface PreinscriptionEligibleProgram {
  rank: number;
  program_id: string;
  program_code: string;
  program_title: string;
  school_code: SchoolCodeLower;
  degree_level: string;
  degree_title: string;
  duration_years: number;
  eligibility_verdict: 'ELIGIBLE' | 'CONDITIONAL_REVIEW' | 'INELIGIBLE';
  compatibility_score: number;
  score_breakdown: EligibilityScoreBreakdown[];
  subject_matches: EligibilitySubjectMatch[];
  explanation: string;
  source_document: string;
}

export interface PreinscriptionPrefill {
  candidate_id: string;
  bac_section?: string | null;
  diploma_stage?: string | null;
  general_average?: number | null;
  key_subject_grades: PreinscriptionPrefillGrade[];
  top_eligible_programs: PreinscriptionEligibleProgram[];
  eligibility_status: 'ELIGIBLE' | 'CONDITIONAL_REVIEW' | 'INELIGIBLE';
  verification_status: 'CONFIRMED_BY_STUDENT' | 'VERIFIED';
}

export interface TranscriptSyncSummary {
  document_id: string;
  document_type: 'RELEVE_BAC' | 'RELEVE_UNIVERSITAIRE';
  diploma_stage: string;
  verification_status: 'PENDING' | 'CONFIRMED_BY_STUDENT' | 'MISMATCH_RH' | 'VERIFIED';
  current_education_level?: string | null;
  current_specialty?: string | null;
  declared_overall_avg?: number | null;
  grades_persisted_count: number;
  grades: ExtractedGradeItem[];
  overall_confidence: number;
  min_confidence: number;
  discrepancy_detected: boolean;
  needs_manual_review: boolean;
  warnings: string[];
  preinscription_prefill?: PreinscriptionPrefill | null;
}

/**
 * Chat & Conversation Types (VISION Front-Office & SA-63 RAG Grounding)
 */
export type CragStatus = 'GROUNDED' | 'LOW_CONFIDENCE' | 'NO_MATCH';

export interface Citation {
  id: string;
  documentTitle: string;
  source_document?: string;
  documentId?: string;
  schoolCode?: string;
  pageNumber?: number;
  section?: string;
  sectionRef?: string;
  url?: string;
  snippet?: string;
  relevanceScore?: number;
}

export type SourceCitation = Citation;

export interface ToolCallTrace {
  tool_name: string;
  sub_agent: VisionSubAgentId;
  permission_level: 'PUBLIC_READ' | 'AUTH_READ' | 'AUTH_STATE_CHANGE';
  arguments?: Record<string, unknown>;
  status: 'EXECUTED' | 'BLOCKED_AUTH' | 'BLOCKED_RBAC' | 'BLOCKED_HITL' | 'ERROR' | 'SKIPPED';
  result_summary?: string | null;
  source_attribution?: string | null;
  latency_ms?: number;
  error?: string | null;
}

export interface TrackRecommendation {
  trackCode: string;
  trackName: string;
  school: SchoolCode;
  compatibilityScore: number; // 0 to 100
  matchingStrengths: string[];
  justification: string;
}

export type VisionSubAgentId =
  | '1.1_Listener'
  | '1.2_Librarian'
  | '1.3_Gatekeeper'
  | '1.4_Reader'
  | '1.5_Advisor'
  | '1.6_Registrar';

export type ChatActionPrompt =
  | 'AUTH_REQUIRED'
  | 'UPLOAD_RELEVE'
  | 'CONFIRM_SHORTLIST'
  | 'BOOK_SLOT';

export interface ChatMessage {
  id: string;
  sender: 'user' | 'vision' | 'system';
  subAgent?: VisionSubAgentId;
  content: string;
  timestamp: string;
  isVoice?: boolean;
  audioDurationSeconds?: number;
  detected_language?: string;
  detectedDialect?: 'French' | 'Tunisian_Derja' | 'Arabizi';
  citations?: SourceCitation[];
  toolCalls?: ToolCallTrace[];
  cragStatus?: CragStatus;
  hasGrounding?: boolean;
  dataSourcesUsed?: string[];
  controlLoopIterations?: number;
  recommendations?: TrackRecommendation[];
  actionPrompt?: ChatActionPrompt;
  actorStage?: ActorStage;
  candidateStatus?: CandidateStatus;
  transcriptSummary?: TranscriptSyncSummary;
  provider?: string;
  modelUsed?: string;
}

/**
 * Candidate Dossier & Profile for Responsables
 */
export interface CandidateDossier {
  id: string;
  candidateNumber: string; // e.g. NAU-2026-0042
  fullName: string;
  email: string;
  phone: string;
  targetSchool: SchoolCode;
  targetTrack: string;
  status: CandidateStatus;
  declaredOrientationScore?: number;
  releveOcrConfidence?: number; // e.g. 0.94
  qcmScore?: number; // e.g. 8/10
  interviewSlot?: {
    date: string;
    startTime: string;
    status: AppointmentStatus;
    responsableName: string;
  };
  briefSummary?: string; // Generated 1-page synthesis by VISION 1.6
  humanDecision?: {
    decidedBy: string;
    decision: HumanDecision;
    notes: string;
    decidedAt: string;
  };
  submittedAt: string;
}

export interface OrientationSubjectGrade {
  subject_name: string;
  grade: number;
  grade_scale: number;
  coefficient?: number | null;
}

export interface OrientationDossierUpsert {
  diploma_level?: string | null;
  bac_section?: string | null;
  general_average?: number | null;
  subject_grades?: OrientationSubjectGrade[] | null;
  target_schools?: SchoolCodeLower[] | null;
  preferred_tracks?: string[] | null;
}

export interface OrientationDossier {
  actor_stage: 'VISITOR' | 'CANDIDATE';
  session_id?: string | null;
  candidate_id?: string | null;
  status: CandidateStatus;
  diploma_level?: string | null;
  bac_section?: string | null;
  general_average?: number | null;
  subject_grades: OrientationSubjectGrade[];
  target_schools: SchoolCodeLower[];
  preferred_tracks: string[];
}

export interface AppointmentSlotItem {
  id: string;
  school_code: SchoolCodeLower;
  responsable_id: string;
  start_time: string;
  end_time: string;
  room_or_link?: string | null;
  status: 'FREE' | 'HELD' | 'BOOKED' | 'CANCELLED';
}

export interface CandidateExecutiveBrief {
  brief_id?: string | null;
  candidate_id: string;
  dossier_id?: string | null;
  candidate_number: string;
  full_name: string;
  target_school: SchoolCode;
  decision_support_flags: string[];
  interview_talking_points: string[];
  summary_markdown: string;
  qcm_summary?: {
    completed: boolean;
    score_pct?: number | null;
    score_out_of_10?: number | null;
    total_questions?: number;
    correct_count?: number;
  } | null;
  vlm_verification?: {
    has_transcript: boolean;
    verification_status: string;
    discrepancy_detected?: boolean;
    needs_manual_review?: boolean;
  } | null;
  hitl_notice: string;
}

export type PreinscriptionStatus =
  | 'PREINSCRIBED'
  | 'QCM_DONE'
  | 'SCHEDULED'
  | 'INTERVIEWED'
  | 'DECIDED'
  | 'WITHDRAWN';

export interface PreinscriptionCreateRequest {
  program_id: string;
  school_code: SchoolCodeLower;
}

export interface Preinscription {
  id: string;
  candidate_id: string;
  program_id: string;
  school_code: SchoolCodeLower;
  dossier_id: string;
  status: PreinscriptionStatus;
  submitted_at: string;
}

export interface PreinscriptionListResponse {
  total: number;
  items: Preinscription[];
}

export type QcmDifficulty = 'easy' | 'medium' | 'hard';
export type QcmCategory = 'logical_reasoning' | 'domain_prerequisites' | 'academic_motivation';
export type QcmOptionKey = 'A' | 'B' | 'C' | 'D';
export type QcmSessionStatus = 'IN_PROGRESS' | 'SUBMITTED';

export interface QcmQuestionPublic {
  id: string;
  school_code: SchoolCodeLower;
  filiere: string;
  track_category: QcmCategory;
  difficulty: QcmDifficulty;
  question_text: string;
  options: Record<QcmOptionKey, string>;
}

export interface QcmSessionStartRequest {
  school_code: SchoolCodeLower;
  question_count?: number;
  filiere?: string | null;
  seed?: number | null;
}

export interface QcmAnswerRequest {
  question_id: string;
  selected_option: QcmOptionKey;
}

export interface QcmSessionResponse {
  session_id: string;
  candidate_id: string;
  dossier_id: string;
  preinscription_id: string;
  school_code: SchoolCodeLower;
  status: QcmSessionStatus;
  total_questions: number;
  answered_count: number;
  current_difficulty: QcmDifficulty;
  current_question?: QcmQuestionPublic | null;
  asked_questions: QcmQuestionPublic[];
  answered_question_ids: string[];
  started_at: string;
  updated_at: string;
  submitted_at?: string | null;
  qcm_result_id?: string | null;
  score_pct?: number | null;
  candidate_status: CandidateStatus;
  hitl_notice: string;
}

/**
 * Academic Program Catalog Entry (UI summary & live backend catalog)
 */
export interface AcademicProgram {
  code: string;
  title: string;
  school: SchoolCode;
  diplomaLevel: 'Licence' | 'Master' | 'Ingénieur';
  description: string;
  officialSource: string;
}

export type BackendDegreeLevel = 'licence' | 'prepa' | 'cycle_ingenieur' | 'master';

export interface CatalogProgramItem {
  id: string;
  code: string;
  school_code: SchoolCodeLower;
  title: string;
  degree_level: BackendDegreeLevel;
  degree_title: string;
  duration_years: number;
  study_modes: string[];
  description: string;
  source_document: string;
  is_active: boolean;
}

export interface KnowledgeDocumentItem {
  id: string;
  code: string;
  title: string;
  description?: string | null;
  school_code: string;
  doc_type: string;
  status: string;
  is_published: boolean;
  index_status: string;
  latest_version_number?: number | null;
  updated_at?: string | null;
}

/**
 * Voice Note & Whisper Transcription Types
 */
export type VoiceNoteMode = 'auto' | 'derja' | 'ar' | 'fr';
export type CampusScope = 'all' | 'IIT' | 'ISB' | 'ISA';

export interface VoiceNoteTranscribeResponse {
  transcript_id: string;
  transcript: string;
  mode: VoiceNoteMode;
  campus_scope: CampusScope;
  requires_review: boolean;
  audio_filename?: string;
  duration_seconds?: number;
  detected_language?: string | null;
  language_probability?: number | null;
  provider?: string | null;
  model_used?: string | null;
  latency_ms?: number | null;
}

export interface VoiceNoteProcessRequest {
  transcript_id: string;
  final_transcript: string;
  campus_scope?: CampusScope;
  mode?: VoiceNoteMode;
  session_id?: string;
}

export interface VoiceNoteProcessResponse {
  transcript_id: string;
  campus_scope: CampusScope;
  mode: VoiceNoteMode;
  final_transcript: string;
  sessionId: string;
  session_id?: string;
  reply: string;
  reply_text?: string;
  subAgent: VisionSubAgentId;
  sub_agent?: VisionSubAgentId;
  detected_language?: string;
  detectedDialect?: 'French' | 'Tunisian_Derja' | 'Arabizi';
  recommendations?: TrackRecommendation[];
  actionPrompt?: ChatActionPrompt;
  citations?: SourceCitation[];
  tool_calls?: ToolCallTrace[];
  crag_status?: CragStatus;
  has_grounding?: boolean;
  rolling_summary?: string | null;
  history_turn_count?: number | null;
  normalized_query?: string | null;
  guardrail_triggered?: boolean;
  guardrail_action?: string | null;
  actor_stage?: ActorStage | string;
  candidate_status?: CandidateStatus;
}
