/** Frozen Milestone 10 TypeScript contracts mirroring backend Pydantic v2 schemas. */

export type AllowedAction = "noop" | "wait" | "focus_app";
export type ActionType =
  | "click"
  | "type_text"
  | "focus_app"
  | "wait"
  | "noop"
  | "complete";
export type ApprovalStatus = "approved" | "denied" | "expired";
export type LoopStage =
  | "pre_step"
  | "observe"
  | "propose"
  | "validate"
  | "approve"
  | "act"
  | "verify"
  | "terminate";
export type TaskRunStatus =
  | "completed"
  | "rejected"
  | "aborted"
  | "failed"
  | "max_steps_reached";
export type ApiTaskState =
  | "queued"
  | "running"
  | "awaiting_approval"
  | TaskRunStatus;

export interface HealthResponse {
  readonly status: "ok";
  readonly real_input_actions_enabled: false;
  readonly autonomy_default: 1;
}

export interface SubmitTaskRequest {
  readonly task_id: string;
  readonly session_id?: string | null;
  readonly task_description: string;
  readonly authorized_by: string;
  readonly authorized_app: string;
  readonly authorized_bundle_id: string;
  readonly allowed_apps: readonly string[];
  readonly allowed_actions: readonly AllowedAction[];
  readonly explicit_human_authorization: true;
  readonly autonomy_level?: 1 | 2;
  readonly explicit_level2_opt_in?: boolean;
  readonly max_steps?: number | null;
  readonly max_plan_steps?: number | null;
}

export interface PendingApprovalView {
  readonly approval_id: string;
  readonly kind: "action" | "plan";
  readonly session_id: string;
  readonly task_id: string;
  readonly step_number: number;
  readonly proposal_or_plan_id: string;
  readonly fingerprint_prefix: string;
  readonly target_app: string;
  readonly window_id: string;
  readonly target_hash_prefix: string;
  readonly risk_tier: string;
  readonly requires_explicit_yes: boolean;
  readonly redacted_summary: string;
  readonly created_at: string;
  readonly expires_at: string;
}

export interface PendingApprovalsResponse {
  readonly items: readonly PendingApprovalView[];
  readonly count: number;
}

export interface ApprovalDecisionRequest {
  readonly decision: "approve" | "deny";
  readonly fingerprint_prefix: string;
  readonly target_hash_prefix: string;
  readonly confirm_text?: string | null;
  readonly reason?: string;
}

export interface ApprovalDecisionAckResponse {
  readonly approval_id: string;
  readonly status: ApprovalStatus;
  readonly decided_at: string;
}

export interface EmergencyStopRequest {
  readonly reason?: string;
}

export interface EmergencyStopResponse {
  readonly session_id: string;
  readonly emergency_stop_triggered: true;
  readonly reason: string;
  readonly triggered_at: string;
  readonly persisted: boolean;
  readonly persistence_failed: boolean;
  readonly persistence_error: string | null;
}

export interface SanitizedTargetSummary {
  readonly app_name: string;
  readonly bundle_id: string;
  readonly pid: number;
  readonly window_id: string;
  readonly redacted_window_title: string;
  readonly screen_state_hash_prefix: string;
  readonly captured_at: string;
}

export interface SanitizedProposalSummary {
  readonly proposal_id: string;
  readonly action_type: ActionType;
  readonly target_app: string;
  readonly proposal_fingerprint_prefix: string;
  readonly parameter_keys: readonly string[];
  readonly redacted_rationale: string;
}

export interface SanitizedApprovalSummary {
  readonly status: ApprovalStatus;
  readonly risk_tier: string | null;
  readonly target_bound: boolean;
  readonly decided_at: string;
  readonly expires_at: string | null;
  readonly redacted_reason: string;
}

export interface SanitizedExecutionSummary {
  readonly status: string;
  readonly executed: boolean;
  readonly partial: boolean;
  readonly completed_chunks: number;
  readonly total_chunks: number;
  readonly approval_invalidated: boolean;
  readonly redacted_detail: string;
  readonly recorded_at: string;
}

export interface LoopAuditEvent {
  readonly session_id: string;
  readonly task_id: string;
  readonly step_number: number;
  readonly stage: LoopStage;
  readonly status: string;
  readonly reason_code: string | null;
  readonly proposal_id: string | null;
  readonly action_type: ActionType | null;
  readonly target_app: string | null;
  readonly window_id: string | null;
  readonly screen_state_hash_prefix: string | null;
  readonly latency_ms: number;
  readonly detail: string;
  readonly recorded_at: string;
}

export interface LoopStepRecord {
  readonly step_number: number;
  readonly pre_target: SanitizedTargetSummary | null;
  readonly proposal: SanitizedProposalSummary | null;
  readonly policy_allowed: boolean | null;
  readonly policy_denial_code: string | null;
  readonly approval: SanitizedApprovalSummary | null;
  readonly execution: SanitizedExecutionSummary | null;
  readonly post_target: SanitizedTargetSummary | null;
  readonly state_changed: boolean | null;
  readonly outcome: string;
  readonly reason_code: string | null;
  readonly detail: string;
  readonly duration_ms: number;
  readonly recorded_at: string;
}

export interface TaskRunResult {
  readonly session_id: string;
  readonly task_id: string;
  readonly redacted_task_description: string;
  readonly terminal_status: TaskRunStatus;
  readonly reason_code: string;
  readonly reason: string;
  readonly steps_attempted: number;
  readonly steps_completed: number;
  readonly step_records: readonly LoopStepRecord[];
  readonly audit_events: readonly LoopAuditEvent[];
  readonly total_latency_ms: number;
  readonly total_prompt_tokens: number;
  readonly total_completion_tokens: number;
  readonly total_tokens: number;
  readonly started_at: string;
  readonly finished_at: string;
}

export interface SanitizedPlanSummary {
  readonly plan_id: string;
  readonly plan_fingerprint_prefix: string;
  readonly step_count: number;
  readonly steps: readonly SanitizedProposalSummary[];
  readonly redacted_summary: string;
}

export interface PlanRunResult {
  readonly session_id: string;
  readonly task_id: string;
  readonly redacted_task_description: string;
  readonly autonomy_level: 2;
  readonly plan_summary: SanitizedPlanSummary | null;
  readonly plan_approved: boolean;
  readonly terminal_status: TaskRunStatus;
  readonly reason_code: string;
  readonly reason: string;
  readonly steps_planned: number;
  readonly steps_attempted: number;
  readonly steps_completed: number;
  readonly step_records: readonly LoopStepRecord[];
  readonly audit_events: readonly LoopAuditEvent[];
  readonly total_latency_ms: number;
  readonly total_prompt_tokens: number;
  readonly total_completion_tokens: number;
  readonly total_tokens: number;
  readonly started_at: string;
  readonly finished_at: string;
}

export interface TaskStatusResponse {
  readonly task_id: string;
  readonly session_id: string;
  readonly autonomy_level: 1 | 2;
  readonly state: ApiTaskState;
  readonly pending_approval: PendingApprovalView | null;
  readonly task_result: TaskRunResult | null;
  readonly plan_result: PlanRunResult | null;
  readonly persisted_run_id: string | null;
  readonly persistence_failed: boolean;
  readonly persistence_error: string | null;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface StoredSessionRecord {
  readonly session_id: string;
  readonly authorized_by: string;
  readonly created_at: string;
  readonly expires_at: string;
  readonly emergency_stop_triggered: boolean;
  readonly emergency_stop_reason: string | null;
  readonly emergency_stop_at: string | null;
}

export interface StoredTaskRunSummary {
  readonly run_id: string;
  readonly session_id: string;
  readonly task_id: string;
  readonly autonomy_level: 1 | 2;
  readonly redacted_task_description: string;
  readonly plan_id: string | null;
  readonly plan_fingerprint_prefix: string | null;
  readonly plan_approved: boolean;
  readonly terminal_status: TaskRunStatus;
  readonly reason_code: string;
  readonly reason: string;
  readonly steps_planned: number;
  readonly steps_attempted: number;
  readonly steps_completed: number;
  readonly total_prompt_tokens: number;
  readonly total_completion_tokens: number;
  readonly total_tokens: number;
  readonly total_latency_ms: number;
  readonly started_at: string;
  readonly finished_at: string;
  readonly expires_at: string;
}

export interface StoredTaskRunDetail {
  readonly summary: StoredTaskRunSummary;
  readonly step_records: readonly LoopStepRecord[];
  readonly audit_events: readonly LoopAuditEvent[];
}

export interface RunListResponse {
  readonly items: readonly StoredTaskRunSummary[];
  readonly count: number;
  readonly limit: number;
  readonly offset: number;
}

export interface AuditEventListResponse {
  readonly items: readonly LoopAuditEvent[];
  readonly count: number;
  readonly limit: number;
  readonly offset: number;
}

export interface DeleteResponse {
  readonly resource_type: "run" | "session";
  readonly resource_id: string;
  readonly deleted: true;
}

export interface PurgeResult {
  readonly runs_deleted: number;
  readonly sessions_deleted: number;
  readonly purged_at: string;
}

export interface ApiErrorResponse {
  readonly error_code: string;
  readonly message: string;
  readonly detail: Record<string, unknown> | null;
}

export type UiDataStatus =
  | "loading"
  | "empty"
  | "success"
  | "offline"
  | "error"
  | "stale";

export type VoiceSessionState =
  | "idle"
  | "armed"
  | "capturing"
  | "streaming"
  | "processing"
  | "stopped"
  | "error";

export type VoiceTurnStatus =
  | "completed"
  | "cancelled"
  | "consent_denied"
  | "emergency_stopped"
  | "timed_out"
  | "failed";

export type VoiceReasonCode =
  | "turn_completed"
  | "user_cancelled"
  | "consent_required"
  | "consent_revoked"
  | "emergency_stop"
  | "turn_timeout"
  | "session_timeout"
  | "audio_limit_exceeded"
  | "provider_error"
  | "provider_unavailable"
  | "active_session_conflict"
  | "invalid_state_transition";

export type VoiceConsentScope =
  | "local_microphone_capture"
  | "send_audio_to_gemini";

export interface AudioFormatSpec {
  readonly encoding: "pcm_s16le";
  readonly sample_rate_hz: 16000 | 24000;
  readonly channels: 1;
  readonly sample_width_bytes: 2;
}

export interface VoiceConsentStatus {
  readonly session_id: string;
  readonly task_id: string;
  readonly local_microphone_capture: boolean;
  readonly send_audio_to_gemini: boolean;
  readonly emergency_stop_active: boolean;
  readonly updated_at: string;
}

export interface VoiceTaskDraft {
  readonly draft_id: string;
  readonly session_id: string;
  readonly task_id: string;
  readonly redacted_task_description: string;
  readonly suggested_app: string | null;
  readonly requires_human_review: true;
  readonly created_at: string;
}

export interface VoiceTurnMetadata {
  readonly turn_id: string;
  readonly session_id: string;
  readonly task_id: string;
  readonly status: VoiceTurnStatus;
  readonly reason_code: VoiceReasonCode;
  readonly provider_name: string;
  readonly model_name: string;
  readonly audio_bytes_sent: number;
  readonly audio_bytes_received: number;
  readonly duration_ms: number;
  readonly latency_ms: number;
  readonly draft_created: boolean;
  readonly error_message: string | null;
  readonly started_at: string;
  readonly finished_at: string;
}

export interface VoiceTurnResult {
  readonly metadata: VoiceTurnMetadata;
  readonly redacted_user_transcript: string;
  readonly redacted_assistant_reply: string;
  readonly task_draft: VoiceTaskDraft | null;
}

export interface VoiceSessionSnapshot {
  readonly session_id: string | null;
  readonly task_id: string | null;
  readonly state: VoiceSessionState;
  readonly consent: VoiceConsentStatus | null;
  readonly active_turn_id: string | null;
  readonly provider_name: string;
  readonly real_input_actions_enabled: false;
  readonly voice_approvals_enabled: false;
  readonly recent_turns: readonly VoiceTurnMetadata[];
  readonly updated_at: string;
}

export interface VoiceConsentUpdateRequest {
  readonly task_id: string;
  readonly scope: VoiceConsentScope;
  readonly granted: boolean;
  readonly actor?: string;
}

export interface SubmitVoiceTurnRequest {
  readonly turn_id: string;
  readonly task_id: string;
  readonly audio_base64: string;
  readonly audio_format?: AudioFormatSpec;
  readonly max_turn_seconds?: number;
  readonly request_audio_reply?: false;
}

export interface VoiceStopRequest {
  readonly reason?: string;
}
