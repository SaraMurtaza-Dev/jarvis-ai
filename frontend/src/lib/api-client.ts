/** Typed browser API client talking exclusively to the local Next.js BFF (/api/jarvis/*). */

import type {
  ApiErrorResponse,
  ApprovalDecisionAckResponse,
  ApprovalDecisionRequest,
  AuditEventListResponse,
  DeleteResponse,
  EmergencyStopRequest,
  EmergencyStopResponse,
  HealthResponse,
  LoopStage,
  PendingApprovalsResponse,
  PurgeResult,
  RunListResponse,
  StoredSessionRecord,
  StoredTaskRunDetail,
  SubmitTaskRequest,
  SubmitVoiceTurnRequest,
  TaskRunStatus,
  TaskStatusResponse,
  VoiceConsentStatus,
  VoiceConsentUpdateRequest,
  VoiceSessionSnapshot,
  VoiceStopRequest,
  VoiceTurnResult,
} from "@/lib/types";

export class JarvisApiError extends Error {
  readonly status: number;
  readonly errorCode: string;
  readonly detail: Record<string, unknown> | null;
  readonly isOffline: boolean;

  constructor(params: {
    status: number;
    errorCode: string;
    message: string;
    detail?: Record<string, unknown> | null;
    isOffline?: boolean;
  }) {
    super(params.message);
    this.name = "JarvisApiError";
    this.status = params.status;
    this.errorCode = params.errorCode;
    this.detail = params.detail ?? null;
    this.isOffline = params.isOffline ?? false;
  }
}

function isApiErrorBody(value: unknown): value is ApiErrorResponse {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof (value as ApiErrorResponse).error_code === "string" &&
    typeof (value as ApiErrorResponse).message === "string"
  );
}

export async function jarvisFetch<T>(
  path: string,
  options?: {
    method?: "GET" | "POST" | "DELETE";
    body?: unknown;
    signal?: AbortSignal;
  }
): Promise<T> {
  const url = `/api/jarvis/${path.replace(/^\/+/, "")}`;
  const init: RequestInit = {
    method: options?.method ?? "GET",
    headers: {
      Accept: "application/json",
      ...(options?.body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    cache: "no-store",
    signal: options?.signal,
  };
  if (options?.body !== undefined) {
    init.body = JSON.stringify(options.body);
  }

  let response: Response;
  try {
    response = await fetch(url, init);
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new JarvisApiError({
      status: 0,
      errorCode: "BACKEND_UNREACHABLE",
      message: "Unable to reach local JARVIS dashboard proxy or FastAPI backend.",
      isOffline: true,
    });
  }

  let parsed: unknown = null;
  const text = await response.text();
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }

  if (!response.ok) {
    const errorCode = isApiErrorBody(parsed)
      ? parsed.error_code
      : response.status === 502 || response.status === 503
        ? "BACKEND_UNREACHABLE"
        : "HTTP_ERROR";
    const message = isApiErrorBody(parsed)
      ? parsed.message
      : `Request failed with HTTP ${response.status}.`;
    const isOffline =
      response.status === 502 ||
      errorCode === "BACKEND_UNREACHABLE";
    throw new JarvisApiError({
      status: response.status,
      errorCode,
      message,
      detail: isApiErrorBody(parsed) ? parsed.detail : null,
      isOffline,
    });
  }

  return parsed as T;
}

export function getHealth(signal?: AbortSignal): Promise<HealthResponse> {
  return jarvisFetch<HealthResponse>("health", { signal });
}

export function getPendingApprovals(
  signal?: AbortSignal
): Promise<PendingApprovalsResponse> {
  return jarvisFetch<PendingApprovalsResponse>("approvals/pending", { signal });
}

export function getSession(
  sessionId: string,
  signal?: AbortSignal
): Promise<StoredSessionRecord> {
  return jarvisFetch<StoredSessionRecord>(
    `sessions/${encodeURIComponent(sessionId.trim())}`,
    { signal }
  );
}

export interface ListRunsParams {
  session_id?: string;
  task_id?: string;
  terminal_status?: TaskRunStatus | "";
  limit?: number;
  offset?: number;
}

export function listRuns(
  params: ListRunsParams = {},
  signal?: AbortSignal
): Promise<RunListResponse> {
  const qs = new URLSearchParams();
  if (params.session_id?.trim()) qs.set("session_id", params.session_id.trim());
  if (params.task_id?.trim()) qs.set("task_id", params.task_id.trim());
  if (params.terminal_status) qs.set("terminal_status", params.terminal_status);
  if (params.limit !== undefined) qs.set("limit", String(params.limit));
  if (params.offset !== undefined) qs.set("offset", String(params.offset));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return jarvisFetch<RunListResponse>(`runs${suffix}`, { signal });
}

export function getRun(
  runId: string,
  signal?: AbortSignal
): Promise<StoredTaskRunDetail> {
  return jarvisFetch<StoredTaskRunDetail>(
    `runs/${encodeURIComponent(runId.trim())}`,
    { signal }
  );
}

export interface ListAuditEventsParams {
  run_id?: string;
  session_id?: string;
  task_id?: string;
  stage?: LoopStage | "";
  limit?: number;
  offset?: number;
}

export function listAuditEvents(
  params: ListAuditEventsParams = {},
  signal?: AbortSignal
): Promise<AuditEventListResponse> {
  const qs = new URLSearchParams();
  if (params.run_id?.trim()) qs.set("run_id", params.run_id.trim());
  if (params.session_id?.trim()) qs.set("session_id", params.session_id.trim());
  if (params.task_id?.trim()) qs.set("task_id", params.task_id.trim());
  if (params.stage) qs.set("stage", params.stage);
  if (params.limit !== undefined) qs.set("limit", String(params.limit));
  if (params.offset !== undefined) qs.set("offset", String(params.offset));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return jarvisFetch<AuditEventListResponse>(`audit-events${suffix}`, { signal });
}

export function submitTask(
  request: SubmitTaskRequest,
  signal?: AbortSignal
): Promise<TaskStatusResponse> {
  return jarvisFetch<TaskStatusResponse>("tasks", {
    method: "POST",
    body: request,
    signal,
  });
}

export function getTaskStatus(
  taskId: string,
  signal?: AbortSignal
): Promise<TaskStatusResponse> {
  return jarvisFetch<TaskStatusResponse>(
    `tasks/${encodeURIComponent(taskId.trim())}`,
    { signal }
  );
}

export function submitApprovalDecision(
  approvalId: string,
  request: ApprovalDecisionRequest,
  signal?: AbortSignal
): Promise<ApprovalDecisionAckResponse> {
  return jarvisFetch<ApprovalDecisionAckResponse>(
    `approvals/${encodeURIComponent(approvalId.trim())}`,
    {
      method: "POST",
      body: request,
      signal,
    }
  );
}

export function triggerEmergencyStop(
  sessionId: string,
  request: EmergencyStopRequest = {},
  signal?: AbortSignal
): Promise<EmergencyStopResponse> {
  return jarvisFetch<EmergencyStopResponse>(
    `sessions/${encodeURIComponent(sessionId.trim())}/emergency-stop`,
    {
      method: "POST",
      body: request,
      signal,
    }
  );
}

export function deleteRun(
  runId: string,
  signal?: AbortSignal
): Promise<DeleteResponse> {
  return jarvisFetch<DeleteResponse>(
    `runs/${encodeURIComponent(runId.trim())}`,
    {
      method: "DELETE",
      signal,
    }
  );
}

export function deleteSession(
  sessionId: string,
  signal?: AbortSignal
): Promise<DeleteResponse> {
  return jarvisFetch<DeleteResponse>(
    `sessions/${encodeURIComponent(sessionId.trim())}`,
    {
      method: "DELETE",
      signal,
    }
  );
}

export function purgeRetention(signal?: AbortSignal): Promise<PurgeResult> {
  return jarvisFetch<PurgeResult>("retention/purge", {
    method: "POST",
    signal,
  });
}

export function getVoiceStatus(
  taskId?: string,
  signal?: AbortSignal
): Promise<VoiceSessionSnapshot> {
  const qs = new URLSearchParams();
  if (taskId?.trim()) qs.set("task_id", taskId.trim());
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return jarvisFetch<VoiceSessionSnapshot>(`voice/status${suffix}`, { signal });
}

export function updateVoiceConsent(
  request: VoiceConsentUpdateRequest,
  signal?: AbortSignal
): Promise<VoiceConsentStatus> {
  return jarvisFetch<VoiceConsentStatus>("voice/consent", {
    method: "POST",
    body: request,
    signal,
  });
}

export function submitVoiceTurn(
  request: SubmitVoiceTurnRequest,
  signal?: AbortSignal
): Promise<VoiceTurnResult> {
  return jarvisFetch<VoiceTurnResult>("voice/turns", {
    method: "POST",
    body: request,
    signal,
  });
}

export function stopVoiceSession(
  request: VoiceStopRequest = {},
  signal?: AbortSignal
): Promise<VoiceSessionSnapshot> {
  return jarvisFetch<VoiceSessionSnapshot>("voice/stop", {
    method: "POST",
    body: request,
    signal,
  });
}

export function resetVoiceSession(
  signal?: AbortSignal
): Promise<VoiceSessionSnapshot> {
  return jarvisFetch<VoiceSessionSnapshot>("voice/reset", {
    method: "POST",
    signal,
  });
}
