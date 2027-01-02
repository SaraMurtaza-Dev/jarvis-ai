"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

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
import {
  AudioCaptureError,
  BrowserAudioRecorder,
  MAX_TURN_DURATION_SECONDS,
  encodePcmBytesToBase64,
  isBrowserMicFeatureEnabled,
  zeroPcmBytes,
  type CapturedAudioClip,
} from "@/lib/audio-capture";
import { usePolling } from "@/lib/hooks";
import type { VoiceConsentScope, VoiceTurnResult } from "@/lib/types";
import { writeVoiceDraftRef } from "@/lib/voice-draft-ref";
import {
  registerLocalRecordingAbortHandler,
  resetLocalVoiceRecordingState,
  setLocalVoiceRecordingState,
} from "@/lib/voice-recording-state";

type CaptureMode = "mocked" | "browser";

/**
 * Generates a small synthetic 0.1s 16 kHz mono PCM16 buffer in base64
 * for mocked push-to-talk evaluation. Never accesses navigator.mediaDevices.
 */
function buildMockPcmBase64(): string {
  const bytes = new Uint8Array(3200);
  for (let i = 0; i < bytes.length; i += 2) {
    bytes[i] = 1;
    bytes[i + 1] = 0;
  }
  return encodePcmBytesToBase64(bytes);
}

export default function VoiceDashboardPage() {
  const router = useRouter();
  const browserMicEnabled = isBrowserMicFeatureEnabled();

  const [captureMode, setCaptureMode] = useState<CaptureMode>("mocked");
  const [taskId, setTaskId] = useState("task-voice-1");
  const [maxTurnSeconds, setMaxTurnSeconds] = useState(10);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<JarvisApiError | null>(null);
  const [captureError, setCaptureError] = useState<string | null>(null);
  const [lastTurn, setLastTurn] = useState<VoiceTurnResult | null>(null);
  const [latchedStopSessionId, setLatchedStopSessionId] = useState<string | null>(null);

  // Browser microphone capture state (strictly in-memory)
  const [isRecordingLocal, setIsRecordingLocal] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [pendingClip, setPendingClip] = useState<CapturedAudioClip | null>(null);

  const isMountedRef = useRef(true);
  const recorderRef = useRef<BrowserAudioRecorder | null>(null);
  const pendingClipRef = useRef<CapturedAudioClip | null>(null);
  const uploadAbortRef = useRef<AbortController | null>(null);

  const clearPendingClip = useCallback(() => {
    if (pendingClipRef.current) {
      zeroPcmBytes(pendingClipRef.current.pcmBytes);
      pendingClipRef.current = null;
    }
    if (isMountedRef.current) {
      setPendingClip(null);
    }
  }, []);

  const abortLocalCaptureAndUpload = useCallback(() => {
    recorderRef.current?.abortAndDispose();
    recorderRef.current = null;
    uploadAbortRef.current?.abort();
    uploadAbortRef.current = null;
    if (isMountedRef.current) {
      setIsRecordingLocal(false);
      setElapsedSeconds(0);
    }
    resetLocalVoiceRecordingState();
    clearPendingClip();
  }, [clearPendingClip]);

  const fetchVoiceStatus = useCallback(
    (signal: AbortSignal) => getVoiceStatus(taskId.trim() || undefined, signal),
    [taskId]
  );

  const voice = usePolling(fetchVoiceStatus, { intervalMs: 3000 });

  const snapshot = voice.data;
  const consent = snapshot?.consent ?? null;
  const currentSessionKey = snapshot?.session_id ?? "__voice_session__";

  const emergencyStopped =
    consent?.emergency_stop_active === true ||
    actionError?.errorCode === "EMERGENCY_STOP_ACTIVE" ||
    (latchedStopSessionId !== null && latchedStopSessionId === currentSessionKey);
  const isOffline =
    voice.status === "offline" ||
    (voice.error?.isOffline ?? false) ||
    (actionError?.isOffline ?? false);
  const isDisabled = voice.error?.errorCode === "VOICE_DISABLED";

  const localMicGranted = consent?.local_microphone_capture === true;
  const cloudAudioGranted = consent?.send_audio_to_gemini === true;

  // Register global Emergency Stop abort handler & unmount/tab-hide/unload cleanup.
  useEffect(() => {
    isMountedRef.current = true;
    const unregisterAbort = registerLocalRecordingAbortHandler(abortLocalCaptureAndUpload);

    const handleVisibilityChange = () => {
      if (typeof document !== "undefined" && document.hidden) {
        abortLocalCaptureAndUpload();
      }
    };
    const handleBeforeUnload = () => {
      abortLocalCaptureAndUpload();
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibilityChange);
    }
    if (typeof window !== "undefined") {
      window.addEventListener("beforeunload", handleBeforeUnload);
    }

    return () => {
      isMountedRef.current = false;
      unregisterAbort();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleVisibilityChange);
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("beforeunload", handleBeforeUnload);
      }
      abortLocalCaptureAndUpload();
    };
  }, [abortLocalCaptureAndUpload]);

  useEffect(() => {
    if (
      consent?.emergency_stop_active === true ||
      actionError?.errorCode === "EMERGENCY_STOP_ACTIVE"
    ) {
      setLatchedStopSessionId(currentSessionKey);
      setLastTurn(null);
      abortLocalCaptureAndUpload();
    }
  }, [
    consent?.emergency_stop_active,
    actionError?.errorCode,
    currentSessionKey,
    abortLocalCaptureAndUpload,
  ]);

  useEffect(() => {
    if (snapshot?.state === "stopped" || isOffline) {
      if (snapshot?.state === "stopped") {
        setLastTurn(null);
      }
      abortLocalCaptureAndUpload();
    }
  }, [snapshot?.state, isOffline, abortLocalCaptureAndUpload]);

  // If local mic consent is revoked while starting, recording, or reviewing, immediately release & discard.
  useEffect(() => {
    if (consent && !consent.local_microphone_capture) {
      if (recorderRef.current || isRecordingLocal || pendingClipRef.current) {
        abortLocalCaptureAndUpload();
      }
    }
  }, [consent, isRecordingLocal, abortLocalCaptureAndUpload]);

  // If cloud audio consent is revoked, discard unsubmitted clip and abort any in-flight upload.
  useEffect(() => {
    if (consent && !consent.send_audio_to_gemini) {
      if (uploadAbortRef.current) {
        uploadAbortRef.current.abort();
        uploadAbortRef.current = null;
      }
      if (pendingClipRef.current) {
        clearPendingClip();
      }
    }
  }, [consent, clearPendingClip]);

  const canSubmitMockTurn =
    voice.status === "success" &&
    snapshot?.state === "armed" &&
    !busyAction &&
    !isRecordingLocal &&
    !isOffline &&
    !isDisabled &&
    !emergencyStopped &&
    localMicGranted &&
    cloudAudioGranted &&
    Boolean(taskId.trim());

  // Gate 1 (local_microphone_capture) authorizes local capture only; never uploads automatically.
  const canStartBrowserRecording =
    browserMicEnabled &&
    captureMode === "browser" &&
    voice.status === "success" &&
    snapshot?.state === "armed" &&
    !busyAction &&
    !isRecordingLocal &&
    !pendingClip &&
    !isOffline &&
    !isDisabled &&
    !emergencyStopped &&
    localMicGranted &&
    Boolean(taskId.trim());

  // Gate 2 (send_audio_to_gemini) + explicit Send Recorded Clip action required for upload.
  const canSendPendingClip =
    pendingClip !== null &&
    voice.status === "success" &&
    snapshot?.state === "armed" &&
    !busyAction &&
    !isRecordingLocal &&
    !isOffline &&
    !isDisabled &&
    !emergencyStopped &&
    localMicGranted &&
    cloudAudioGranted &&
    Boolean(taskId.trim());

  const handleToggleConsent = async (scope: VoiceConsentScope, granted: boolean) => {
    if (busyAction || !taskId.trim()) return;
    if (!granted) {
      if (scope === "local_microphone_capture") {
        abortLocalCaptureAndUpload();
      } else {
        uploadAbortRef.current?.abort();
        uploadAbortRef.current = null;
        clearPendingClip();
      }
    }
    setBusyAction(`consent:${scope}`);
    setActionError(null);
    setCaptureError(null);
    try {
      await updateVoiceConsent({
        task_id: taskId.trim(),
        scope,
        granted,
        actor: "human-operator",
      });
      if (isMountedRef.current) {
        voice.refresh();
      }
    } catch (err) {
      if (isMountedRef.current) {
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
      }
    } finally {
      if (isMountedRef.current) {
        setBusyAction(null);
      }
    }
  };

  const handleStartBrowserRecording = async () => {
    if (!canStartBrowserRecording) return;
    setCaptureError(null);
    setActionError(null);
    clearPendingClip();

    const clampedMax = Math.min(
      MAX_TURN_DURATION_SECONDS,
      Math.max(1, Math.floor(maxTurnSeconds))
    );
    const recorder = new BrowserAudioRecorder();
    recorderRef.current = recorder;

    setBusyAction("mic_start");
    try {
      await recorder.start({
        maxDurationSeconds: clampedMax,
        onTick: (elapsed) => {
          if (!isMountedRef.current || recorderRef.current !== recorder) return;
          setElapsedSeconds(elapsed);
          setLocalVoiceRecordingState({
            isRecordingLocal: true,
            elapsedSeconds: elapsed,
            maxSeconds: clampedMax,
          });
        },
        onLimitReached: (clip) => {
          // Automatic timeout stops capture and notifies page even when 0 samples arrived.
          if (recorderRef.current === recorder) {
            recorderRef.current = null;
          }
          resetLocalVoiceRecordingState();
          if (!isMountedRef.current) {
            zeroPcmBytes(clip?.pcmBytes);
            return;
          }
          setIsRecordingLocal(false);
          setElapsedSeconds(0);
          if (!clip) {
            setCaptureError("Recording limit reached with no audio samples captured.");
            return;
          }
          pendingClipRef.current = clip;
          setPendingClip(clip);
        },
      });
      // Guard against async cancellation/revocation/unmount while getUserMedia/addModule was pending.
      if (!isMountedRef.current || recorderRef.current !== recorder) {
        recorder.abortAndDispose();
        resetLocalVoiceRecordingState();
        if (isMountedRef.current) {
          setIsRecordingLocal(false);
          setElapsedSeconds(0);
        }
        return;
      }
      if (recorder.isRecording) {
        setIsRecordingLocal(true);
        setElapsedSeconds(0);
        setLocalVoiceRecordingState({
          isRecordingLocal: true,
          elapsedSeconds: 0,
          maxSeconds: clampedMax,
        });
      }
    } catch (err) {
      recorder.abortAndDispose();
      if (recorderRef.current === recorder) {
        recorderRef.current = null;
      }
      resetLocalVoiceRecordingState();
      if (isMountedRef.current) {
        setIsRecordingLocal(false);
        setElapsedSeconds(0);
        setCaptureError(
          err instanceof AudioCaptureError
            ? err.message
            : "Failed to start browser microphone capture."
        );
      }
    } finally {
      if (isMountedRef.current) {
        setBusyAction((prev) => (prev === "mic_start" ? null : prev));
      }
    }
  };

  const handleStopBrowserRecording = () => {
    const recorder = recorderRef.current;
    if (!recorder || !isRecordingLocal) return;
    const clip = recorder.stop(false);
    recorderRef.current = null;
    setIsRecordingLocal(false);
    setElapsedSeconds(0);
    resetLocalVoiceRecordingState();
    if (!clip) {
      setCaptureError("No audio samples were captured. Try recording again.");
      return;
    }
    // Manual Stop Recording ALWAYS enters Pending Confirmation (ZERO auto-upload).
    pendingClipRef.current = clip;
    setPendingClip(clip);
  };

  const handleCancelBrowserRecording = () => {
    abortLocalCaptureAndUpload();
    setCaptureError(null);
  };

  const handleSendPendingClip = async () => {
    if (!canSendPendingClip || !pendingClipRef.current) return;
    const clip = pendingClipRef.current;
    const controller = new AbortController();
    uploadAbortRef.current = controller;

    setBusyAction("turn");
    setActionError(null);
    setCaptureError(null);
    try {
      const audioBase64 = encodePcmBytesToBase64(clip.pcmBytes);
      const boundedSeconds = Math.min(
        MAX_TURN_DURATION_SECONDS,
        Math.max(1, Math.ceil(clip.durationSeconds))
      );
      const result = await submitVoiceTurn(
        {
          turn_id: `turn-${Date.now().toString(36)}`,
          task_id: taskId.trim(),
          audio_base64: audioBase64,
          audio_format: {
            encoding: "pcm_s16le",
            sample_rate_hz: clip.sampleRateHz,
            channels: clip.channels,
            sample_width_bytes: clip.sampleWidthBytes,
          },
          max_turn_seconds: boundedSeconds,
          request_audio_reply: false,
        },
        controller.signal
      );
      if (!isMountedRef.current || controller.signal.aborted) {
        return;
      }
      setLastTurn(result);
      voice.refresh();
    } catch (err) {
      if (!isMountedRef.current) {
        return;
      }
      setLastTurn(null);
      if (!controller.signal.aborted && (err as { name?: string })?.name !== "AbortError") {
        setActionError(
          err instanceof JarvisApiError
            ? err
            : new JarvisApiError({
                status: 0,
                errorCode: "UNEXPECTED_ERROR",
                message: "Failed to upload recorded voice clip.",
              })
        );
      }
      voice.refresh();
    } finally {
      if (uploadAbortRef.current === controller) {
        uploadAbortRef.current = null;
      }
      clearPendingClip();
      if (isMountedRef.current) {
        setBusyAction((prev) => (prev === "turn" ? null : prev));
      }
    }
  };

  const handleSubmitMockTurn = async () => {
    if (!canSubmitMockTurn) return;
    setBusyAction("turn");
    setActionError(null);
    setCaptureError(null);
    try {
      const result = await submitVoiceTurn({
        turn_id: `turn-${Date.now().toString(36)}`,
        task_id: taskId.trim(),
        audio_base64: buildMockPcmBase64(),
        max_turn_seconds: 10,
        request_audio_reply: false,
      });
      if (!isMountedRef.current) return;
      setLastTurn(result);
      voice.refresh();
    } catch (err) {
      if (!isMountedRef.current) return;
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
      if (isMountedRef.current) {
        setBusyAction(null);
      }
    }
  };

  const handleStopVoice = async () => {
    if (busyAction) return;
    abortLocalCaptureAndUpload();
    setBusyAction("stop");
    setActionError(null);
    setCaptureError(null);
    setLastTurn(null);
    try {
      await stopVoiceSession({ reason: "Operator stopped voice session from dashboard" });
      if (isMountedRef.current) {
        voice.refresh();
      }
    } catch (err) {
      if (isMountedRef.current) {
        setActionError(
          err instanceof JarvisApiError
            ? err
            : new JarvisApiError({
                status: 0,
                errorCode: "UNEXPECTED_ERROR",
                message: "Failed to stop voice session.",
              })
        );
      }
    } finally {
      if (isMountedRef.current) {
        setBusyAction(null);
      }
    }
  };

  const handleResetVoice = async () => {
    if (busyAction) return;
    abortLocalCaptureAndUpload();
    setBusyAction("reset");
    setActionError(null);
    setCaptureError(null);
    try {
      await resetVoiceSession();
      if (isMountedRef.current) {
        setLastTurn(null);
        voice.refresh();
      }
    } catch (err) {
      if (isMountedRef.current) {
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
      }
    } finally {
      if (isMountedRef.current) {
        setBusyAction(null);
      }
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
            Voice Supervision (Push-to-Talk)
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
          <span
            data-testid="voice-transport-badge"
            className={`rounded-full border px-3 py-1 font-medium ${
              captureMode === "browser" && browserMicEnabled
                ? "border-amber-600/70 bg-amber-950/60 text-amber-200"
                : "border-sky-700/70 bg-sky-950/60 text-sky-300"
            }`}
          >
            {captureMode === "browser" && browserMicEnabled
              ? "Browser Mic Mode (AudioWorklet · Manual Confirm)"
              : "Mocked Transport — No Live Mic"}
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

      {isRecordingLocal && (
        <div
          role="status"
          data-testid="voice-recording-live-banner"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-red-500/80 bg-red-950/70 p-4 text-sm text-red-100"
        >
          <div className="flex items-center gap-2.5">
            <span className="h-2.5 w-2.5 animate-pulse rounded-full bg-red-400" />
            <span className="font-semibold">
              Microphone Live (Local Capture Only) — {elapsedSeconds}s / {maxTurnSeconds}s
            </span>
          </div>
          <span className="text-xs text-red-200">
            Audio stays in memory; nothing uploads until you explicitly confirm.
          </span>
        </div>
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

      {captureError && (
        <div
          role="alert"
          data-testid="voice-capture-error"
          className="rounded-xl border border-amber-700/80 bg-amber-950/50 p-4 text-xs text-amber-200"
        >
          <span className="font-semibold">Microphone capture error:</span> {captureError}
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

          <div className="grid gap-3 text-xs sm:grid-cols-2">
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

          {browserMicEnabled && (
            <div
              data-testid="voice-capture-mode-selector"
              className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
            >
              <div className="font-medium text-slate-300">Capture Mode</div>
              <div className="mt-2 flex flex-wrap gap-4 text-slate-200">
                <label className="flex items-center gap-2">
                  <input
                    type="radio"
                    name="voice_capture_mode"
                    checked={captureMode === "mocked"}
                    disabled={isRecordingLocal || Boolean(busyAction)}
                    onChange={() => {
                      clearPendingClip();
                      setCaptureMode("mocked");
                    }}
                  />
                  <span>Mocked PTT (Default)</span>
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="radio"
                    name="voice_capture_mode"
                    checked={captureMode === "browser"}
                    disabled={isRecordingLocal || Boolean(busyAction)}
                    onChange={() => setCaptureMode("browser")}
                  />
                  <span>Browser Microphone PTT (Opt-In)</span>
                </label>
              </div>
            </div>
          )}

          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="voice-task-id" className="block text-xs font-medium text-slate-300">
                Bound Task ID
              </label>
              <input
                id="voice-task-id"
                type="text"
                value={taskId}
                onChange={(e) => setTaskId(e.target.value)}
                disabled={Boolean(busyAction) || isRecordingLocal}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-sm text-white"
              />
            </div>
            {browserMicEnabled && captureMode === "browser" && (
              <div>
                <label
                  htmlFor="voice-max-seconds"
                  className="block text-xs font-medium text-slate-300"
                >
                  Max Recording Seconds (1–30)
                </label>
                <input
                  id="voice-max-seconds"
                  type="number"
                  min={1}
                  max={MAX_TURN_DURATION_SECONDS}
                  value={maxTurnSeconds}
                  onChange={(e) =>
                    setMaxTurnSeconds(
                      Math.min(
                        MAX_TURN_DURATION_SECONDS,
                        Math.max(1, Number(e.target.value) || 1)
                      )
                    )
                  }
                  disabled={Boolean(busyAction) || isRecordingLocal}
                  className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-white"
                />
              </div>
            )}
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

          {/* Pending Confirmation Card for Recorded Browser Audio (ZERO auto-upload) */}
          {pendingClip && (
            <div
              data-testid="voice-pending-clip-card"
              className="space-y-2.5 rounded-xl border border-amber-600/80 bg-amber-950/40 p-4 text-xs"
            >
              <p className="font-semibold text-amber-200">
                {pendingClip.stoppedByLimit
                  ? "Recording limit reached — microphone stopped. Confirm upload or discard."
                  : "Recording stopped — confirm upload or discard."}
              </p>
              <p className="text-slate-300">
                Captured{" "}
                <span className="font-mono font-semibold text-white">
                  {pendingClip.durationSeconds.toFixed(2)}s
                </span>{" "}
                ({pendingClip.pcmBytes.byteLength} bytes, 16 kHz mono PCM16, in-memory only).
              </p>
              {!cloudAudioGranted && (
                <p className="text-rose-300">
                  Grant <code className="font-mono">send_audio_to_gemini</code> before
                  uploading this clip.
                </p>
              )}
              <div className="flex flex-wrap gap-2 pt-1">
                <button
                  type="button"
                  data-testid="send-recorded-clip-btn"
                  disabled={!canSendPendingClip}
                  onClick={() => void handleSendPendingClip()}
                  className="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {busyAction === "turn" ? "Uploading Clip…" : "Send Recorded Clip"}
                </button>
                <button
                  type="button"
                  data-testid="discard-recorded-clip-btn"
                  disabled={Boolean(busyAction)}
                  onClick={clearPendingClip}
                  className="rounded-lg border border-slate-600 bg-slate-800 px-3 py-1.5 text-xs font-semibold text-slate-200 hover:bg-slate-700 disabled:opacity-50"
                >
                  Discard Clip
                </button>
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-3 pt-2">
            {captureMode === "browser" && browserMicEnabled ? (
              isRecordingLocal ? (
                <>
                  <button
                    type="button"
                    data-testid="stop-browser-recording-btn"
                    onClick={handleStopBrowserRecording}
                    className="rounded-lg bg-amber-600 px-4 py-2 text-sm font-semibold text-white hover:bg-amber-500"
                  >
                    Stop Recording
                  </button>
                  <button
                    type="button"
                    data-testid="cancel-browser-recording-btn"
                    onClick={handleCancelBrowserRecording}
                    className="rounded-lg border border-slate-600 bg-slate-800 px-3.5 py-2 text-xs font-semibold text-slate-200 hover:bg-slate-700"
                  >
                    Cancel &amp; Discard
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  data-testid="start-browser-recording-btn"
                  disabled={!canStartBrowserRecording}
                  onClick={() => void handleStartBrowserRecording()}
                  className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {busyAction === "mic_start" ? "Requesting Mic…" : "Start Recording"}
                </button>
              )
            ) : (
              <button
                type="button"
                data-testid="submit-mock-voice-turn-btn"
                disabled={!canSubmitMockTurn}
                onClick={() => void handleSubmitMockTurn()}
                className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {busyAction === "turn" ? "Processing Turn…" : "Send Mocked PTT Turn"}
              </button>
            )}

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
              Grant separated consents and complete a push-to-talk turn to generate a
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
