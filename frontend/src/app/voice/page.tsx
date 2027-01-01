"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import {
  JarvisApiError,
  getVoiceStatus,
  resetVoiceSession,
  stopVoiceSession,
  submitVoiceTurn,
  updateVoiceConsent,
} from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";
import type { VoiceConsentScope, VoiceTurnResult } from "@/lib/types";
import { writeVoiceDraftRef } from "@/lib/voice-draft-ref";

/**
 * Generates a small synthetic 0.1s 16 kHz mono PCM16 silence/tone buffer in base64
 * for mocked push-to-talk evaluation. Never accesses navigator.mediaDevices or a microphone.
 */
function buildMockPcmBase64(): string {
  const bytes = new Uint8Array(3200);
  for (let i = 0; i < bytes.length; i += 2) {
    bytes[i] = 1;
    bytes[i + 1] = 0;
  }
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

export default function VoiceDashboardPage() {
  const router = useRouter();

  const [taskId, setTaskId] = useState("task-voice-1");
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<JarvisApiError | null>(null);
  const [lastTurn, setLastTurn] = useState<VoiceTurnResult | null>(null);
  const [latchedStopSessionId, setLatchedStopSessionId] = useState<string | null>(null);

  const fetchVoiceStatus = useCallback(
    (signal: AbortSignal) => getVoiceStatus(taskId.trim() || undefined, signal),
    [taskId]
  );

  const voice = usePolling(fetchVoiceStatus, { intervalMs: 3000 });

  const snapshot = voice.data;
  const consent = snapshot?.consent ?? null;
  const currentSessionKey = snapshot?.session_id ?? "__voice_session__";

  useEffect(() => {
    if (
      consent?.emergency_stop_active === true ||
      actionError?.errorCode === "EMERGENCY_STOP_ACTIVE"
    ) {
      setLatchedStopSessionId(currentSessionKey);
      setLastTurn(null);
    }
  }, [consent?.emergency_stop_active, actionError?.errorCode, currentSessionKey]);

  useEffect(() => {
    if (snapshot?.state === "stopped") {
      setLastTurn(null);
    }
  }, [snapshot?.state]);

  const emergencyStopped =
    consent?.emergency_stop_active === true ||
    actionError?.errorCode === "EMERGENCY_STOP_ACTIVE" ||
    (latchedStopSessionId !== null && latchedStopSessionId === currentSessionKey);
  const isOffline =
    voice.status === "offline" || (actionError?.isOffline ?? false);
  const isDisabled = voice.error?.errorCode === "VOICE_DISABLED";

  const localMicGranted = consent?.local_microphone_capture === true;
  const cloudAudioGranted = consent?.send_audio_to_gemini === true;
  const canSubmitTurn =
    voice.status === "success" &&
    snapshot?.state === "armed" &&
    !busyAction &&
    !isOffline &&
    !isDisabled &&
    !emergencyStopped &&
    localMicGranted &&
    cloudAudioGranted &&
    Boolean(taskId.trim());

  const handleToggleConsent = async (scope: VoiceConsentScope, granted: boolean) => {
    if (busyAction || !taskId.trim()) return;
    setBusyAction(`consent:${scope}`);
    setActionError(null);
    try {
      await updateVoiceConsent({
        task_id: taskId.trim(),
        scope,
        granted,
        actor: "human-operator",
      });
      voice.refresh();
    } catch (err) {
      setActionError(
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to update voice consent.",
            })
      );
      voice.refresh();
    } finally {
      setBusyAction(null);
    }
  };

  const handleSubmitMockTurn = async () => {
    if (!canSubmitTurn) return;
    setBusyAction("turn");
    setActionError(null);
    try {
      const result = await submitVoiceTurn({
        turn_id: `turn-${Date.now().toString(36)}`,
        task_id: taskId.trim(),
        audio_base64: buildMockPcmBase64(),
        max_turn_seconds: 10,
        request_audio_reply: false,
      });
      setLastTurn(result);
      voice.refresh();
    } catch (err) {
      setLastTurn(null);
      setActionError(
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to submit voice turn.",
            })
      );
      voice.refresh();
    } finally {
      setBusyAction(null);
    }
  };

  const handleStopVoice = async () => {
    if (busyAction) return;
    setBusyAction("stop");
    setActionError(null);
    setLastTurn(null);
    try {
      await stopVoiceSession({ reason: "Operator stopped voice session from dashboard" });
      voice.refresh();
    } catch (err) {
      setActionError(
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to stop voice session.",
            })
      );
    } finally {
      setBusyAction(null);
    }
  };

  const handleResetVoice = async () => {
    if (busyAction) return;
    setBusyAction("reset");
    setActionError(null);
    try {
      await resetVoiceSession();
      setLastTurn(null);
      voice.refresh();
    } catch (err) {
      setActionError(
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to reset voice session.",
            })
      );
      voice.refresh();
    } finally {
      setBusyAction(null);
    }
  };

  const canReviewDraft =
    Boolean(lastTurn?.task_draft) &&
    !emergencyStopped &&
    snapshot?.state !== "stopped" &&
    !isOffline;

  const handleReviewDraft = () => {
    if (!canReviewDraft || !lastTurn?.task_draft) return;
    writeVoiceDraftRef(lastTurn.task_draft);
    router.push("/tasks/new");
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">
            Voice Supervision (Mocked Push-to-Talk)
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Non-authoritative voice task drafting behind separated consent gates. Voice can
            never approve actions, execute desktop input, or clear an emergency stop.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="rounded-full border border-emerald-700/70 bg-emerald-950/60 px-3 py-1 font-medium text-emerald-300">
            Voice Approvals: Disabled
          </span>
          <span className="rounded-full border border-sky-700/70 bg-sky-950/60 px-3 py-1 font-medium text-sky-300">
            Mocked Transport — No Live Mic
          </span>
        </div>
      </div>

      {voice.status !== "success" && (
        <DataStateBanner
          status={voice.status}
          error={voice.error}
          lastUpdatedAt={voice.lastUpdatedAt}
          emptyTitle="Voice control plane unavailable"
          emptyDescription="Voice status is not currently available."
          onRetry={voice.refresh}
        />
      )}

      {emergencyStopped && (
        <div
          role="alert"
          data-testid="voice-emergency-stop-banner"
          className="rounded-xl border border-rose-700/80 bg-rose-950/60 p-4 text-sm text-rose-100"
        >
          <p className="font-semibold">Emergency Stop Latched</p>
          <p className="mt-1 text-xs text-rose-200">
            Voice capture, consent grants, and session resets are permanently locked for this
            session while emergency stop is active.
          </p>
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          data-testid="voice-action-error"
          className="rounded-xl border border-rose-700/80 bg-rose-950/50 p-4 text-xs text-rose-200"
        >
          <span className="font-semibold">
            {actionError.isOffline
              ? "Backend offline"
              : `Voice request failed (${actionError.errorCode})`}
            :
          </span>{" "}
          {actionError.message}
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        {/* Session & Separated Consent Controls */}
        <section className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-base font-semibold text-white">
              Session &amp; Separated Consent Controls
            </h2>
            {snapshot && <StatusBadge value={snapshot.state} />}
          </div>

          <div className="grid gap-3 sm:grid-cols-2 text-xs">
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div className="text-slate-400">Session ID</div>
              <div className="mt-1 font-mono text-slate-100">
                {snapshot?.session_id ?? "—"}
              </div>
            </div>
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div className="text-slate-400">Provider</div>
              <div className="mt-1 font-mono text-slate-100">
                {snapshot?.provider_name ?? "—"}
              </div>
            </div>
          </div>

          <div>
            <label htmlFor="voice-task-id" className="block text-xs font-medium text-slate-300">
              Bound Task ID
            </label>
            <input
              id="voice-task-id"
              type="text"
              value={taskId}
              onChange={(e) => setTaskId(e.target.value)}
              disabled={Boolean(busyAction)}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-sm text-white"
            />
          </div>

          <div className="space-y-3">
            <div className="flex items-center justify-between rounded-xl border border-slate-800 bg-slate-950/60 p-3.5">
              <div>
                <p className="text-sm font-medium text-slate-100">
                  Local Microphone Capture
                </p>
                <p className="text-xs text-slate-400">
                  Scope: <code className="font-mono">local_microphone_capture</code> (never
                  implies cloud upload)
                </p>
              </div>
              <button
                type="button"
                data-testid="toggle-local-mic-consent"
                disabled={Boolean(busyAction) || isOffline || isDisabled || emergencyStopped}
                onClick={() =>
                  void handleToggleConsent("local_microphone_capture", !localMicGranted)
                }
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50 ${
                  localMicGranted
                    ? "border border-amber-600/70 bg-amber-950/70 text-amber-200 hover:bg-amber-900/70"
                    : "bg-sky-600 text-white hover:bg-sky-500"
                }`}
              >
                {localMicGranted ? "Revoke Local Mic" : "Grant Local Mic"}
              </button>
            </div>

            <div className="flex items-center justify-between rounded-xl border border-slate-800 bg-slate-950/60 p-3.5">
              <div>
                <p className="text-sm font-medium text-slate-100">
                  Send Audio to Gemini
                </p>
                <p className="text-xs text-slate-400">
                  Scope: <code className="font-mono">send_audio_to_gemini</code> (never
                  implies local capture or screen upload)
                </p>
              </div>
              <button
                type="button"
                data-testid="toggle-send-audio-consent"
                disabled={Boolean(busyAction) || isOffline || isDisabled || emergencyStopped}
                onClick={() =>
                  void handleToggleConsent("send_audio_to_gemini", !cloudAudioGranted)
                }
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50 ${
                  cloudAudioGranted
                    ? "border border-rose-600/70 bg-rose-950/70 text-rose-200 hover:bg-rose-900/70"
                    : "bg-sky-600 text-white hover:bg-sky-500"
                }`}
              >
                {cloudAudioGranted ? "Revoke Cloud Audio" : "Grant Cloud Audio"}
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-3 pt-2">
            <button
              type="button"
              data-testid="submit-mock-voice-turn-btn"
              disabled={!canSubmitTurn}
              onClick={() => void handleSubmitMockTurn()}
              className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {busyAction === "turn" ? "Processing Turn…" : "Send Mocked PTT Turn"}
            </button>

            <button
              type="button"
              data-testid="stop-voice-session-btn"
              disabled={Boolean(busyAction) || isOffline || isDisabled}
              onClick={() => void handleStopVoice()}
              className="rounded-lg border border-rose-700/80 bg-rose-950/60 px-3.5 py-2 text-xs font-semibold text-rose-200 hover:bg-rose-900/70 disabled:opacity-50"
            >
              Stop Voice Session
            </button>

            <button
              type="button"
              data-testid="reset-voice-session-btn"
              disabled={
                Boolean(busyAction) ||
                isOffline ||
                isDisabled ||
                emergencyStopped ||
                (snapshot?.state !== "stopped" && snapshot?.state !== "error")
              }
              onClick={() => void handleResetVoice()}
              className="rounded-lg border border-slate-700 bg-slate-800 px-3.5 py-2 text-xs font-semibold text-slate-200 hover:bg-slate-700 disabled:opacity-50"
            >
              Reset Session
            </button>
          </div>
        </section>

        {/* Ephemeral Turn Output & Non-Authoritative Draft */}
        <section className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-base font-semibold text-white">
            Ephemeral Turn Output &amp; Task Draft
          </h2>
          <p className="text-xs text-slate-400">
            Transcripts are redacted and ephemeral (never persisted to SQLite). Drafts require
            explicit human review and submission in <code className="font-mono">/tasks/new</code>.
          </p>

          {!lastTurn ? (
            <div className="rounded-xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-400">
              Grant both separated consents and send a mocked push-to-talk turn to generate a
              non-authoritative task draft.
            </div>
          ) : (
            <div className="space-y-4" data-testid="voice-turn-output">
              <div className="flex items-center justify-between text-xs">
                <span className="font-mono text-slate-300">{lastTurn.metadata.turn_id}</span>
                <StatusBadge value={lastTurn.metadata.status} />
              </div>

              <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3.5 text-xs">
                <div className="font-semibold uppercase tracking-wider text-slate-400">
                  Redacted Transcript
                </div>
                <p className="mt-1 text-slate-100">
                  {lastTurn.redacted_user_transcript || "—"}
                </p>
                <div className="mt-3 font-semibold uppercase tracking-wider text-slate-400">
                  Assistant Reply
                </div>
                <p className="mt-1 text-slate-200">
                  {lastTurn.redacted_assistant_reply || "—"}
                </p>
              </div>

              {lastTurn.task_draft && (
                <div
                  data-testid="voice-task-draft-card"
                  className="space-y-3 rounded-xl border border-amber-700/70 bg-amber-950/30 p-4 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-amber-200">
                      Draft Only — Requires Human Review &amp; Explicit Submission
                    </span>
                    <span className="font-mono text-slate-400">
                      {lastTurn.task_draft.draft_id}
                    </span>
                  </div>
                  <p className="text-sm text-white">
                    {lastTurn.task_draft.redacted_task_description}
                  </p>
                  {lastTurn.task_draft.suggested_app && (
                    <p className="text-slate-300">
                      Suggested App:{" "}
                      <span className="font-mono font-semibold text-slate-100">
                        {lastTurn.task_draft.suggested_app}
                      </span>
                    </p>
                  )}
                  <button
                    type="button"
                    data-testid="review-draft-in-task-form-btn"
                    disabled={!canReviewDraft}
                    onClick={handleReviewDraft}
                    className="rounded-lg bg-sky-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    Review in Task Form
                  </button>
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Bounded In-Memory Recent Turn Metadata */}
      <section className="space-y-3 rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold text-white">
            Recent Voice Turn Metadata (Bounded In-Memory)
          </h2>
          <span className="text-xs text-slate-400">
            Zero raw audio or transcript storage
          </span>
        </div>

        {!snapshot || snapshot.recent_turns.length === 0 ? (
          <p className="text-xs text-slate-400">No voice turns recorded in this session yet.</p>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-slate-800">
            <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
              <thead className="bg-slate-950/60 uppercase text-slate-400">
                <tr>
                  <th className="px-4 py-2.5">Turn ID</th>
                  <th className="px-4 py-2.5">Status</th>
                  <th className="px-4 py-2.5">Reason</th>
                  <th className="px-4 py-2.5">Audio Sent</th>
                  <th className="px-4 py-2.5">Duration</th>
                  <th className="px-4 py-2.5">Draft</th>
                  <th className="px-4 py-2.5">Finished</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80">
                {snapshot.recent_turns.map((turn) => (
                  <tr key={turn.turn_id}>
                    <td className="px-4 py-2 font-mono text-slate-200">{turn.turn_id}</td>
                    <td className="px-4 py-2">
                      <StatusBadge value={turn.status} />
                    </td>
                    <td className="px-4 py-2 font-mono text-slate-300">{turn.reason_code}</td>
                    <td className="px-4 py-2 text-slate-300">{turn.audio_bytes_sent} B</td>
                    <td className="px-4 py-2 text-slate-300">
                      {turn.duration_ms.toFixed(0)} ms
                    </td>
                    <td className="px-4 py-2 text-slate-300">
                      {turn.draft_created ? "Yes" : "No"}
                    </td>
                    <td className="px-4 py-2 text-slate-400">
                      {formatUtcTime(turn.finished_at)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
