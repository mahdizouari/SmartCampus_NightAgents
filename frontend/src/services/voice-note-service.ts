import { apiClient } from '@/lib/api-client';
import { normalizeRoleToActorStage } from '@/services/auth-service';
import {
  CampusScope,
  ChatMessage,
  VoiceNoteMode,
  VoiceNoteProcessRequest,
  VoiceNoteProcessResponse,
  VoiceNoteTranscribeResponse,
} from '@/types';
import { chatService } from '@/services/chat-service';

class VoiceNoteService {
  /**
   * Step 1: Transcribe recorded audio with Whisper STT.
   * Does NOT invoke LLM; propagates real HTTP/network errors instead of masking with fake text.
   */
  public async transcribe(
    audioBlob: Blob,
    mode: VoiceNoteMode = 'auto',
    campusScope: CampusScope = 'all',
  ): Promise<VoiceNoteTranscribeResponse> {
    const formData = new FormData();
    const mime = audioBlob.type || 'audio/webm';
    let extension = 'webm';
    if (mime.includes('mp4')) extension = 'mp4';
    else if (mime.includes('ogg')) extension = 'ogg';
    else if (mime.includes('wav')) extension = 'wav';
    else if (mime.includes('mp3') || mime.includes('mpeg')) extension = 'mp3';

    formData.append('audio', audioBlob, `voice-note.${extension}`);
    formData.append('mode', mode);
    formData.append('campus_scope', campusScope);

    return apiClient.upload<VoiceNoteTranscribeResponse>(
      '/voice-notes/transcribe',
      formData,
      { timeoutMs: 120000 },
    );
  }

  /**
   * Step 2: Route confirmed transcript to VISION supervisor pipeline.
   */
  public async process(payload: VoiceNoteProcessRequest): Promise<ChatMessage> {
    const activeGuestSid = payload.session_id || apiClient.getStoredGuestSessionId() || undefined;
    const res = await apiClient.post<VoiceNoteProcessResponse>(
      '/voice-notes/process',
      {
        ...payload,
        session_id: activeGuestSid,
      },
      { timeoutMs: 120000 },
    );

    const userMsg: ChatMessage = {
      id: `usr-${Date.now()}`,
      sender: 'user',
      content: payload.final_transcript,
      timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
      isVoice: true,
    };
    chatService.appendMessage(userMsg);

    const returnedSid = res.session_id || res.sessionId;
    if (returnedSid && !activeGuestSid) {
      apiClient.setStoredGuestSessionId(returnedSid);
    }
    const botMsg: ChatMessage = {
      id: `vis-${Date.now()}`,
      sender: 'vision',
      subAgent: res.subAgent || res.sub_agent,
      content: res.reply || res.reply_text || '',
      timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
      detected_language: res.detected_language,
      detectedDialect: res.detectedDialect,
      recommendations: res.recommendations,
      citations: res.citations,
      toolCalls: res.tool_calls,
      cragStatus: res.crag_status,
      hasGrounding: res.has_grounding,
      actionPrompt: res.actionPrompt,
      actorStage: res.actor_stage
        ? normalizeRoleToActorStage(res.actor_stage, false)
        : undefined,
      candidateStatus: res.candidate_status,
    };
    chatService.appendMessage(botMsg);
    return botMsg;
  }
}

export const voiceNoteService = new VoiceNoteService();
