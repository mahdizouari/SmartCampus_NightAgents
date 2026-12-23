'use client';

import React, { createContext, useContext, useEffect, useState } from 'react';

export type UiLang = 'fr' | 'en' | 'ar';

const STORAGE_KEY = 'smartcampus_ui_lang';

export interface UiDictionary {
  brandSubtitle: string;
  login: string;
  logout: string;
  responsablePortal: string;
  candidateLabel: string;
  visitorLabel: string;
  newChat: string;
  welcomeGreeting: string;
  welcomeSubtitle: string;
  starterPrompts: { label: string; prompt: string }[];
  inputPlaceholder: string;
  inputPlaceholderAuth: string;
  attachTooltip: string;
  attachTooltipAnon: string;
  voiceTooltip: string;
  send: string;
  thinking: string;
  uploadingVlm: string;
  recordingTitle: string;
  recordingHint: string;
  cancel: string;
  transcribe: string;
  footerDisclaimer: string;
  sourcesLabel: (count: number) => string;
  groundedBadge: string;
  lowConfBadge: string;
  noMatchBadge: string;
  authTitle: string;
  authSubtitle: string;
  authInfoBanner: string;
  fullNameLabel: string;
  fullNamePlaceholder: string;
  emailLabel: string;
  emailPlaceholder: string;
  consentText: string;
  sendOtpBtn: string;
  sendingOtp: string;
  otpLabel: string;
  otpSentTo: string;
  verifyOtpBtn: string;
  verifyingOtp: string;
  changeEmail: string;
  invalidEmail: string;
  acceptConsentErr: string;
  invalidOtpErr: string;
  selectedTrackPrefix: string;
  clearSelection: string;
  ctaAuthText: string;
  ctaAuthBtn: string;
  ctaShortlistText: string;
  ctaShortlistBtn: string;
  ctaUploadText: string;
  ctaUploadBtn: string;
  ctaBookText: string;
  ctaBookBtn: string;
  noMatchLocalizedReply: string;
  voiceNoteLabel: string;
  sendError: string;
  transcriptExtractError: string;
  micUnsupportedError: string;
  micTranscriptionError: string;
  voiceProcessError: string;
  bookSlotAutoMsg: string;
  confirmShortlistAutoMsg: string;
  transcriptNeedsReviewMsg: (fileName: string, count: number) => string;
  transcriptSavedMsg: (fileName: string, count: number) => string;
  authHeroTitle: string;
  authHeroSubtitle: string;
  authBenefit1: string;
  authBenefit2: string;
  authBenefit3: string;
  authStepEmail: string;
  authStepOtp: string;
  authEmailHint: string;
  codeSentFeedback: (email: string, devCode?: string) => string;
  voiceReviewTitle: string;
  voiceReviewBadge: string;
  voiceReviewHint: string;
  voiceReviewAudioPrefix: (seconds: number) => string;
  voiceReviewPlaceholder: string;
  voiceTranscribingShort: string;
  voiceTranscribingBanner: string;
  voiceReviewControlNote: string;
  voiceRetranscribeBtn: string;
  voiceSendToVisionBtn: string;
  voiceSendingBtn: string;
  micTooShortError: string;
  micPermissionDeniedError: string;
  micNotFoundError: string;
  micGenericError: (detail: string) => string;
  micStartError: string;
  journeyBtnLabel: string;
  journeyBtnTooltip: string;
  authOrDivider: string;
  authGoogleBtn: string;
  authGoogleConfigHint: string;
  authGoogleError: string;
  authReasonAuthRequired: string;
  authReasonUpload: string;
  authReasonShortlist: string;
  authReasonPreinscription: string;
  authReasonRdv: string;
  authMergeSuccessBanner: (turnsMerged: number) => string;
}

const DICTIONARIES: Record<UiLang, UiDictionary> = {
  fr: {
    brandSubtitle: 'IIT · ISB · ISA — NAU Sfax',
    login: 'Connexion',
    logout: 'Déconnexion',
    responsablePortal: 'Portail Responsable',
    candidateLabel: 'Candidat',
    visitorLabel: 'Vous',
    newChat: 'Nouvelle conversation',
    welcomeGreeting: 'Bonjour, comment puis-je vous aider\u202F?',
    welcomeSubtitle:
      'Posez vos questions sur les formations, conditions d’admission et démarches de l’IIT, l’ISB et l’ISA — en Français, Arabe, Derja ou Arabizi.',
    starterPrompts: [
      {
        label: 'Filières d’ingénieur & licences IIT',
        prompt: 'Quelles sont les filières d’ingénieur et licences à l’IIT ?',
      },
      {
        label: 'Comparer Prépa vs Licence',
        prompt: 'Compare Prépa vs Licence à l’IIT pour un bachelier.',
      },
      {
        label: 'Formations Business à l’ISB',
        prompt: 'Quelles sont les licences disponibles à l’ISB ?',
      },
    ],
    inputPlaceholder: 'Écrivez votre question (Français, العربية, Derja ou Arabizi)...',
    inputPlaceholderAuth: 'Écrivez votre message ou posez une question...',
    attachTooltip: 'Joindre un relevé de notes (PDF, PNG, JPG)',
    attachTooltipAnon: 'Connectez-vous pour joindre votre relevé de notes',
    voiceTooltip: 'Poser une question à la voix',
    send: 'Envoyer',
    thinking: 'VISION prépare votre réponse…',
    uploadingVlm: 'Analyse de votre relevé en cours…',
    recordingTitle: 'Enregistrement vocal',
    recordingHint: 'Parlez naturellement en Français, Anglais, Arabe ou Derja',
    cancel: 'Annuler',
    transcribe: 'Transcrire',
    footerDisclaimer:
      'Assistant d’orientation NAU · Les décisions finales d’admission sont prises exclusivement par l’administration.',
    sourcesLabel: (n) => (n > 1 ? `${n} sources officielles` : '1 source officielle'),
    groundedBadge: 'Source vérifiée',
    lowConfBadge: 'À confirmer',
    noMatchBadge: 'Info non disponible',
    authTitle: 'Connexion',
    authSubtitle: 'Accédez à votre espace personnel avec un code reçu par email',
    authInfoBanner:
      'Votre conversation actuelle est automatiquement conservée après connexion pour poursuivre vos démarches.',
    fullNameLabel: 'Nom complet (optionnel)',
    fullNamePlaceholder: 'Votre nom complet',
    emailLabel: 'Adresse email',
    emailPlaceholder: 'nom@exemple.com',
    consentText:
      'J’accepte le traitement de mes données conformément à la loi INPDP (n°\u00A02004\u201163) pour mon orientation NAU.',
    sendOtpBtn: 'Recevoir mon code par email',
    sendingOtp: 'Envoi en cours…',
    otpLabel: 'Code de vérification (6 chiffres)',
    otpSentTo: 'Code envoyé à',
    verifyOtpBtn: 'Valider et me connecter',
    verifyingOtp: 'Vérification…',
    changeEmail: 'Modifier l’adresse email',
    invalidEmail: 'Veuillez saisir une adresse email valide.',
    acceptConsentErr: 'Veuillez accepter le consentement INPDP pour continuer.',
    invalidOtpErr: 'Veuillez saisir le code à 6 chiffres reçu.',
    selectedTrackPrefix: 'Filière retenue :',
    clearSelection: 'Retirer',
    ctaAuthText:
      'Activez votre espace Candidat pour déposer votre relevé officiel et sauvegarder votre dossier.',
    ctaAuthBtn: 'Créer mon espace',
    ctaShortlistText:
      'Ces formations vous intéressent ? Enregistrez votre sélection dans votre dossier.',
    ctaShortlistBtn: 'Enregistrer mes choix',
    ctaUploadText:
      'Déposez votre relevé de notes (PDF, PNG ou JPG) pour pré-remplir votre dossier.',
    ctaUploadBtn: 'Téléverser mon relevé',
    ctaBookText:
      'Dossier prêt : consultez les créneaux d’entretien avec le Responsable NAU.',
    ctaBookBtn: 'Choisir un créneau',
    noMatchLocalizedReply:
      'Je ne dispose d’aucun document officiel NAU (IIT / ISB / ISA) permettant de confirmer cette information. Afin de ne jamais inventer de frais, seuils d’admission, dates limites ou conditions non vérifiées, je ne peux pas répondre sans source officielle. Veuillez confirmer directement auprès du Responsable NAU ou du secrétariat de l’établissement.',
    voiceNoteLabel: 'Note vocale transcrite',
    sendError: 'Une erreur est survenue lors de l’envoi du message.',
    transcriptExtractError:
      'Impossible d’extraire le relevé (vérifiez votre connexion ou le format PDF/PNG/JPG).',
    micUnsupportedError: 'L’enregistrement audio n’est pas supporté sur ce navigateur.',
    micTranscriptionError: 'Erreur de transcription vocale.',
    voiceProcessError: 'Erreur de traitement vocal.',
    bookSlotAutoMsg: 'Je souhaite consulter les créneaux d’entretien disponibles.',
    confirmShortlistAutoMsg: 'Je confirme ma sélection de filières pour mon dossier.',
    transcriptNeedsReviewMsg: (fileName, count) =>
      `J’ai analysé votre relevé (${fileName}) — ${count} matières détectées. Vérifiez les champs signalés avant validation.`,
    transcriptSavedMsg: (fileName, count) =>
      `Votre relevé (${fileName}) a été extrait et enregistré (${count} matières).`,
    authHeroTitle: 'Votre espace Candidat NAU',
    authHeroSubtitle: 'Connexion instantanée sans mot de passe par code sécurisé.',
    authBenefit1: 'Votre conversation actuelle est 100 % conservée',
    authBenefit2: 'Analyse IA automatique de votre relevé (PDF / image)',
    authBenefit3: 'Sauvegarde de vos filières et prise de rendez-vous',
    authStepEmail: 'Email',
    authStepOtp: 'Vérification',
    authEmailHint: 'Compatible Gmail, Outlook ou toute adresse email personnelle.',
    codeSentFeedback: (email, devCode) =>
      devCode
        ? `Code envoyé à ${email} (pré-rempli automatiquement en mode local : ${devCode}).`
        : `Un code de vérification à 6 chiffres a été envoyé à ${email}.`,
    voiceReviewTitle: 'Vérification de votre note vocale',
    voiceReviewBadge: 'Relecture requise',
    voiceReviewHint: 'Relisez ou ajustez le texte avant l’envoi à VISION.',
    voiceReviewAudioPrefix: (seconds) => `Audio (${seconds}s) · `,
    voiceReviewPlaceholder: 'Transcription de votre message vocal (modifiable)...',
    voiceTranscribingShort: 'Transcription en cours…',
    voiceTranscribingBanner: 'Transcription vocale en cours… Veuillez patienter.',
    voiceReviewControlNote: 'Vous gardez le contrôle avant envoi.',
    voiceRetranscribeBtn: 'Re-transcrire',
    voiceSendToVisionBtn: 'Envoyer à VISION',
    voiceSendingBtn: 'Envoi…',
    micTooShortError:
      'Enregistrement audio trop court ou vide. Parlez au moins 1 seconde puis cliquez sur Transcrire.',
    micPermissionDeniedError:
      'Accès au microphone refusé. Autorisez le microphone dans votre navigateur.',
    micNotFoundError: 'Aucun microphone détecté sur cet appareil.',
    micGenericError: (detail) => `Erreur microphone : ${detail}`,
    micStartError: 'Impossible de démarrer l’enregistrement audio.',
    journeyBtnLabel: 'Parcours',
    journeyBtnTooltip: 'Relevé VLM, QCM & Rendez-vous',
    authOrDivider: 'ou',
    authGoogleBtn: 'Continuer avec Google',
    authGoogleConfigHint:
      'Google OAuth est prêt (ajoutez NEXT_PUBLIC_GOOGLE_CLIENT_ID pour l’activer en production).',
    authGoogleError: 'Échec de la connexion Google OAuth. Veuillez réessayer.',
    authReasonAuthRequired:
      'Connexion requise pour poursuivre cette action protégée (votre historique reste conservé).',
    authReasonUpload:
      'Connectez-vous pour déposer et analyser votre relevé de notes officiel (VLM).',
    authReasonShortlist:
      'Connectez-vous pour sauvegarder votre shortlist personnalisée et lancer la suite.',
    authReasonPreinscription:
      'Connectez-vous pour pré-remplir et soumettre votre dossier de préinscription.',
    authReasonRdv:
      'Connectez-vous pour réserver et suivre votre créneau d’entretien.',
    authMergeSuccessBanner: (turnsMerged) =>
      turnsMerged > 0
        ? `Session invité fusionnée : ${turnsMerged} message(s), faits et shortlist conservés dans votre compte.`
        : 'Votre compte est connecté et votre conversation reste entièrement conservée.',
  },
  en: {
    brandSubtitle: 'IIT · ISB · ISA — NAU Sfax',
    login: 'Sign in',
    logout: 'Sign out',
    responsablePortal: 'Admin Portal',
    candidateLabel: 'Applicant',
    visitorLabel: 'You',
    newChat: 'New chat',
    welcomeGreeting: 'Hello, how can I help you today?',
    welcomeSubtitle:
      'Ask anything about programs, admission requirements, and enrollment at IIT, ISB, and ISA — in English, French, Arabic, or Tunisian Derja.',
    starterPrompts: [
      {
        label: 'Engineering & Bachelor tracks at IIT',
        prompt: 'What engineering and bachelor programs are offered at IIT?',
      },
      {
        label: 'Compare Prep Cycle vs Bachelor',
        prompt: 'Compare the Preparatory Cycle vs Bachelor program at IIT for a high school graduate.',
      },
      {
        label: 'Business programs at ISB',
        prompt: 'What bachelor programs are available at ISB?',
      },
    ],
    inputPlaceholder: 'Ask your question (English, French, Arabic, or Derja)...',
    inputPlaceholderAuth: 'Write your message or ask a question...',
    attachTooltip: 'Upload academic transcript (PDF, PNG, JPG)',
    attachTooltipAnon: 'Sign in to upload your academic transcript',
    voiceTooltip: 'Ask using your voice',
    send: 'Send',
    thinking: 'VISION is preparing your answer…',
    uploadingVlm: 'Analyzing your transcript…',
    recordingTitle: 'Voice recording',
    recordingHint: 'Speak naturally in English, French, Arabic, or Derja',
    cancel: 'Cancel',
    transcribe: 'Transcribe',
    footerDisclaimer:
      'NAU Orientation Assistant · Final admission decisions are made exclusively by university admissions staff.',
    sourcesLabel: (n) => (n > 1 ? `${n} official sources` : '1 official source'),
    groundedBadge: 'Verified source',
    lowConfBadge: 'Verify details',
    noMatchBadge: 'Info unavailable',
    authTitle: 'Sign in',
    authSubtitle: 'Access your applicant space with a one-time email code',
    authInfoBanner:
      'Your current conversation is automatically preserved after sign-in so you can continue seamlessly.',
    fullNameLabel: 'Full name (optional)',
    fullNamePlaceholder: 'Your full name',
    emailLabel: 'Email address',
    emailPlaceholder: 'name@example.com',
    consentText:
      'I consent to data processing under INPDP Law (No.\u00A02004\u201163) for my NAU orientation and application.',
    sendOtpBtn: 'Send verification code',
    sendingOtp: 'Sending…',
    otpLabel: '6-digit verification code',
    otpSentTo: 'Code sent to',
    verifyOtpBtn: 'Verify & sign in',
    verifyingOtp: 'Verifying…',
    changeEmail: 'Change email address',
    invalidEmail: 'Please enter a valid email address.',
    acceptConsentErr: 'Please accept the INPDP privacy consent to continue.',
    invalidOtpErr: 'Please enter the 6-digit verification code.',
    selectedTrackPrefix: 'Selected program:',
    clearSelection: 'Remove',
    ctaAuthText:
      'Sign in to your applicant space to upload your official transcript and save your application.',
    ctaAuthBtn: 'Sign in',
    ctaShortlistText:
      'Interested in these programs? Save your selection to your application file.',
    ctaShortlistBtn: 'Save my choices',
    ctaUploadText:
      'Upload your academic transcript (PDF, PNG, or JPG) to pre-fill your application.',
    ctaUploadBtn: 'Upload transcript',
    ctaBookText:
      'Your file is ready: view available interview slots with an NAU admissions advisor.',
    ctaBookBtn: 'Book an interview',
    noMatchLocalizedReply:
      'I could not find an official NAU (IIT / ISB / ISA) document confirming this information. To never invent tuition fees, admission thresholds, deadlines, or unverified requirements, I cannot answer without an official source. Please confirm directly with the NAU Admissions Office.',
    voiceNoteLabel: 'Transcribed voice note',
    sendError: 'An error occurred while sending your message.',
    transcriptExtractError:
      'Unable to extract the transcript (please check your connection or PDF/PNG/JPG format).',
    micUnsupportedError: 'Audio recording is not supported in this browser.',
    micTranscriptionError: 'Voice transcription failed.',
    voiceProcessError: 'Voice processing failed.',
    bookSlotAutoMsg: 'I would like to view available interview slots.',
    confirmShortlistAutoMsg: 'I confirm my selected programs for my application.',
    transcriptNeedsReviewMsg: (fileName, count) =>
      `I analyzed your transcript (${fileName}) — ${count} subjects detected. Please review the highlighted fields before confirming.`,
    transcriptSavedMsg: (fileName, count) =>
      `Your transcript (${fileName}) has been extracted and saved (${count} subjects).`,
    authHeroTitle: 'Your NAU Applicant Space',
    authHeroSubtitle: 'Instant passwordless sign-in with a secure one-time code.',
    authBenefit1: 'Your current conversation is automatically preserved',
    authBenefit2: 'Automatic AI extraction of your transcript (PDF / photo)',
    authBenefit3: 'Save preferred programs and book your admissions interview',
    authStepEmail: 'Email',
    authStepOtp: 'Verify code',
    authEmailHint: 'Works with Gmail, Outlook, or any personal email address.',
    codeSentFeedback: (email, devCode) =>
      devCode
        ? `Code sent to ${email} (auto-filled in local dev mode: ${devCode}).`
        : `A 6-digit verification code has been sent to ${email}.`,
    voiceReviewTitle: 'Review your voice note',
    voiceReviewBadge: 'Review required',
    voiceReviewHint: 'Review or edit the text before sending it to VISION.',
    voiceReviewAudioPrefix: (seconds) => `Audio (${seconds}s) · `,
    voiceReviewPlaceholder: 'Voice note transcription (editable)...',
    voiceTranscribingShort: 'Transcribing…',
    voiceTranscribingBanner: 'Voice transcription in progress… Please wait.',
    voiceReviewControlNote: 'You stay in full control before sending.',
    voiceRetranscribeBtn: 'Re-transcribe',
    voiceSendToVisionBtn: 'Send to VISION',
    voiceSendingBtn: 'Sending…',
    micTooShortError:
      'Audio recording is too short or empty. Speak for at least 1 second then click Transcribe.',
    micPermissionDeniedError:
      'Microphone access denied. Please allow microphone access in your browser.',
    micNotFoundError: 'No microphone detected on this device.',
    micGenericError: (detail) => `Microphone error: ${detail}`,
    micStartError: 'Unable to start audio recording.',
    journeyBtnLabel: 'Journey',
    journeyBtnTooltip: 'Transcript VLM, Quiz & Interview Booking',
    authOrDivider: 'or',
    authGoogleBtn: 'Continue with Google',
    authGoogleConfigHint:
      'Google OAuth is ready (set NEXT_PUBLIC_GOOGLE_CLIENT_ID to enable it in production).',
    authGoogleError: 'Google OAuth sign-in failed. Please try again.',
    authReasonAuthRequired:
      'Sign-in required to continue this protected action (your conversation is kept).',
    authReasonUpload:
      'Sign in to upload and extract your official academic transcript (VLM).',
    authReasonShortlist:
      'Sign in to save your personalized shortlist and continue your journey.',
    authReasonPreinscription:
      'Sign in to prefill and submit your pre-inscription application.',
    authReasonRdv:
      'Sign in to book and manage your admissions interview slot.',
    authMergeSuccessBanner: (turnsMerged) =>
      turnsMerged > 0
        ? `Guest session merged: ${turnsMerged} message(s), declared facts and shortlist saved to your account.`
        : 'You are signed in and your current conversation has been preserved.',
  },
  ar: {
    brandSubtitle: 'IIT · ISB · ISA — الجامعة الأمريكية الخاصة بصفاقس',
    login: 'تسجيل الدخول',
    logout: 'خروج',
    responsablePortal: 'فضاء المسؤول',
    candidateLabel: 'مترشح',
    visitorLabel: 'أنت',
    newChat: 'محادثة جديدة',
    welcomeGreeting: 'مرحباً، كيف يمكنني مساعدتك اليوم؟',
    welcomeSubtitle:
      'اسأل بحرية حول التكوينات وشروط القبول والتسجيل في IIT و ISB و ISA — بالعربية، الدارجة التونسية، الفرنسية أو العربيزي.',
    starterPrompts: [
      {
        label: 'تخصصات الهندسة والإجازات في IIT',
        prompt: 'شنوة الفيليارات متاع الهندسة والإجازة في الـ IIT؟',
      },
      {
        label: 'مقارنة بين البريبا والإجازة',
        prompt: 'شنوة الفرق بين البريبا والليسونس في IIT؟',
      },
      {
        label: 'برامج إدارة الأعمال في ISB',
        prompt: 'ما هي التخصصات المتوفرة في ISB؟',
      },
    ],
    inputPlaceholder: 'اكتب سؤالك هنا (العربية، الدارجة، الفرنسية أو العربيزي)...',
    inputPlaceholderAuth: 'اكتب رسالتك أو اسأل حول ملفك...',
    attachTooltip: 'إرفاق كشف الأعداد (PDF, PNG, JPG)',
    attachTooltipAnon: 'سجّل دخولك لإرفاق كشف الأعداد الرسمي',
    voiceTooltip: 'طرح سؤال بالصوت',
    send: 'إرسال',
    thinking: 'VISION بصدد إعداد الإجابة…',
    uploadingVlm: 'جاري تحليل كشف الأعداد…',
    recordingTitle: 'تسجيل صوتي',
    recordingHint: 'تحدث بطبيعتك بالعربية، الدارجة، الفرنسية أو الإنجليزية',
    cancel: 'إلغاء',
    transcribe: 'تحويل إلى نص',
    footerDisclaimer:
      'مساعد التوجيه الجامعي NAU · قرارات القبول النهائية تتخذ حصرياً من قبل الإدارة.',
    sourcesLabel: (n) => (n > 1 ? `${n} مصادر رسمية` : 'مصدر رسمي واحد'),
    groundedBadge: 'مصدر موثق',
    lowConfBadge: 'للتثبت',
    noMatchBadge: 'معلومة غير متوفرة',
    authTitle: 'تسجيل الدخول',
    authSubtitle: 'الدخول الآمن إلى فضائك الشخصي عبر رمز تحقق يُرسل بالبريد الإلكتروني',
    authInfoBanner:
      'يتم حفظ محادثتك الحالية تلقائياً بعد تسجيل الدخول لمواصلة إجراءاتك بكل سهولة.',
    fullNameLabel: 'الاسم الكامل (اختياري)',
    fullNamePlaceholder: 'الاسم الكامل',
    emailLabel: 'البريد الإلكتروني',
    emailPlaceholder: 'name@example.com',
    consentText:
      'أوافق على معالجة معطياتي وفقاً لقانون INPDP (عدد\u00A02004\u201163) في إطار طلب التوجيه لدى NAU.',
    sendOtpBtn: 'إرسال رمز التحقق',
    sendingOtp: 'جاري الإرسال…',
    otpLabel: 'رمز التحقق (6 أرقام)',
    otpSentTo: 'تم إرسال الرمز إلى',
    verifyOtpBtn: 'تأكيد الدخول',
    verifyingOtp: 'جاري التحقق…',
    changeEmail: 'تغيير البريد الإلكتروني',
    invalidEmail: 'يرجى إدخال بريد إلكتروني صحيح.',
    acceptConsentErr: 'يرجى الموافقة على شرط حماية المعطيات للمتابعة.',
    invalidOtpErr: 'يرجى إدخال رمز التحقق المتكون من 6 أرقام.',
    selectedTrackPrefix: 'التخصص المختار:',
    clearSelection: 'إزالة',
    ctaAuthText:
      'فعّل فضاء المترشح لإيداع كشف الأعداد الرسمي وحفظ ملف التوجيه الخاص بك.',
    ctaAuthBtn: 'تسجيل الدخول',
    ctaShortlistText:
      'هل تهمك هذه التكوينات؟ احفظ اختيارك الآن في ملفك الشخصي.',
    ctaShortlistBtn: 'حفظ اختياراتي',
    ctaUploadText:
      'أرفق كشف الأعداد (PDF أو صورة) لملء ملفك تلقائياً.',
    ctaUploadBtn: 'إرفاق كشف الأعداد',
    ctaBookText:
      'ملفك جاهز: اختر موعد المقابلة مع المسؤول عن القبول في NAU.',
    ctaBookBtn: 'حجز موعد مقابلة',
    noMatchLocalizedReply:
      'لا أتوفر حالياً على وثيقة رسمية من جامعة NAU (IIT / ISB / ISA) تؤكد هذه المعلومة. حتى لا أقدم أبداً رسوماً أو شروط قبول أو آجالاً غير موثقة، لا يمكنني الإجابة بدون مصدر رسمي. يرجى التثبت مباشرة لدى إدارة القبول في NAU.',
    voiceNoteLabel: 'رسالة صوتية محوّلة إلى نص',
    sendError: 'حدث خطأ أثناء إرسال الرسالة.',
    transcriptExtractError:
      'تعذّر استخراج كشف الأعداد (تحقق من الاتصال أو صيغة الملف PDF/PNG/JPG).',
    micUnsupportedError: 'التسجيل الصوتي غير مدعوم في هذا المتصفح.',
    micTranscriptionError: 'حدث خطأ أثناء تحويل الصوت إلى نص.',
    voiceProcessError: 'حدث خطأ أثناء معالجة الرسالة الصوتية.',
    bookSlotAutoMsg: 'أرغب في الاطلاع على مواعيد المقابلات المتاحة.',
    confirmShortlistAutoMsg: 'أؤكد اختياري للتخصصات في ملف الترشح الخاص بي.',
    transcriptNeedsReviewMsg: (fileName, count) =>
      `تم تحليل كشف الأعداد (${fileName}) — تم رصد ${count} مواد. يرجى مراجعة الخانات المحددة قبل التأكيد.`,
    transcriptSavedMsg: (fileName, count) =>
      `تم استخراج وحفظ كشف الأعداد (${fileName}) بنجاح (${count} مواد).`,
    authHeroTitle: 'فضاء المترشح — جامعة NAU',
    authHeroSubtitle: 'دخول فوري وآمن بدون كلمة مرور عبر رمز تحقق سريع.',
    authBenefit1: 'يتم الاحتفاظ بمحادثتك الحالية تلقائياً بالكامل',
    authBenefit2: 'تحليل ذكي وتلقائي لكشف الأعداد (PDF أو صورة)',
    authBenefit3: 'حفظ التخصصات المختارة وحجز موعد المقابلة',
    authStepEmail: 'البريد',
    authStepOtp: 'رمز التحقق',
    authEmailHint: 'يعمل مع Gmail أو Outlook أو أي بريد إلكتروني شخصي.',
    codeSentFeedback: (email, devCode) =>
      devCode
        ? `تم إرسال الرمز إلى ${email} (تم ملؤه تلقائياً في الوضع المحلي: ${devCode}).`
        : `تم إرسال رمز تحقق من 6 أرقام إلى ${email}.`,
    voiceReviewTitle: 'مراجعة رسالتك الصوتية',
    voiceReviewBadge: 'مراجعة مطلوبة',
    voiceReviewHint: 'راجع أو عدّل النص قبل إرساله إلى VISION.',
    voiceReviewAudioPrefix: (seconds) => `تسجيل (${seconds} ث) · `,
    voiceReviewPlaceholder: 'نص الرسالة الصوتية (قابل للتعديل)...',
    voiceTranscribingShort: 'جاري التحويل إلى نص…',
    voiceTranscribingBanner: 'جاري تحويل الصوت إلى نص… يرجى الانتظار.',
    voiceReviewControlNote: 'أنت تتحكم بالكامل قبل الإرسال.',
    voiceRetranscribeBtn: 'إعادة التحويل',
    voiceSendToVisionBtn: 'إرسال إلى VISION',
    voiceSendingBtn: 'جاري الإرسال…',
    micTooShortError:
      'التسجيل الصوتي قصير جداً أو فارغ. تحدث لثانية واحدة على الأقل ثم اضغط على تحويل إلى نص.',
    micPermissionDeniedError:
      'تم رفض الوصول إلى الميكروفون. يرجى السماح به من إعدادات المتصفح.',
    micNotFoundError: 'لم يتم اكتشاف أي ميكروفون على هذا الجهاز.',
    micGenericError: (detail) => `خطأ في الميكروفون: ${detail}`,
    micStartError: 'تعذّر بدء التسجيل الصوتي.',
    journeyBtnLabel: 'المسار',
    journeyBtnTooltip: 'كشف الأعداد، الاختبار التوجيهي والمقابلة',
    authOrDivider: 'أو',
    authGoogleBtn: 'المتابعة عبر Google',
    authGoogleConfigHint:
      'تسجيل الدخول عبر Google جاهز (أضف NEXT_PUBLIC_GOOGLE_CLIENT_ID لتفعيله).',
    authGoogleError: 'تعذّر تسجيل الدخول عبر Google. يرجى المحاولة مرة أخرى.',
    authReasonAuthRequired:
      'تسجيل الدخول مطلوب لمواصلة هذا الإجراء المحمي (يتم حفظ محادثتك بالكامل).',
    authReasonUpload:
      'سجّل الدخول لتحميل كشف الأعداد الرسمي واستخراجه تلقائياً (VLM).',
    authReasonShortlist:
      'سجّل الدخول لحفظ قائمة التخصصات المقترحة ومواصلة إجراءاتك.',
    authReasonPreinscription:
      'سجّل الدخول لتعبئة وإرسال طلب التسجيل الأولي.',
    authReasonRdv:
      'سجّل الدخول لحجز ومتابعة موعد المقابلة.',
    authMergeSuccessBanner: (turnsMerged) =>
      turnsMerged > 0
        ? `تم دمج جلسة الزائر بنجاح: تم حفظ ${turnsMerged} رسالة وقائمة التخصصات والمعطيات في حسابك.`
        : 'تم تسجيل الدخول بنجاح مع الاحتفاظ الكامل بمحادثتك الحالية.',
  },
};

interface LanguageContextValue {
  lang: UiLang;
  dir: 'ltr' | 'rtl';
  t: UiDictionary;
  setLang: (next: UiLang) => void;
}

const LanguageContext = createContext<LanguageContextValue>({
  lang: 'fr',
  dir: 'ltr',
  t: DICTIONARIES.fr,
  setLang: () => undefined,
});

function detectInitialLang(): UiLang {
  if (typeof window === 'undefined') return 'fr';
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved === 'fr' || saved === 'en' || saved === 'ar') {
      return saved;
    }
  } catch {
    // ignore storage errors
  }
  const sysLang = (navigator.language || '').toLowerCase();
  if (sysLang.startsWith('ar')) return 'ar';
  if (sysLang.startsWith('en')) return 'en';
  return 'fr';
}

export const LanguageProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [lang, setLangState] = useState<UiLang>('fr');

  useEffect(() => {
    const detected = detectInitialLang();
    if (detected !== 'fr') {
      // Sync after hydration without SSR mismatch
      const id = window.requestAnimationFrame(() => setLangState(detected));
      return () => window.cancelAnimationFrame(id);
    }
    return undefined;
  }, []);

  useEffect(() => {
    if (typeof document !== 'undefined') {
      document.documentElement.lang = lang;
      document.documentElement.dir = lang === 'ar' ? 'rtl' : 'ltr';
    }
  }, [lang]);

  const setLang = (next: UiLang) => {
    setLangState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // ignore storage errors
    }
  };

  return (
    <LanguageContext.Provider
      value={{
        lang,
        dir: lang === 'ar' ? 'rtl' : 'ltr',
        t: DICTIONARIES[lang],
        setLang,
      }}
    >
      {children}
    </LanguageContext.Provider>
  );
};

export function useLanguage(): LanguageContextValue {
  return useContext(LanguageContext);
}
