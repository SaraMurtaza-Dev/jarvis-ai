"use client";

import { useEffect, useState } from "react";

import { formatUtcTime } from "@/components/StatusBanners";
import { JarvisApiError, triggerEmergencyStop } from "@/lib/api-client";
import type { EmergencyStopResponse } from "@/lib/types";

export interface EmergencyStopModalProps {
  readonly open: boolean;
  readonly initialSessionId?: string;
  readonly onClose: () => void;
  readonly onStopped?: (response: EmergencyStopResponse) => void;
}

export function EmergencyStopModal({
  open,
  initialSessionId = "",
  onClose,
  onStopped,
}: EmergencyStopModalProps) {
  const [sessionId, setSessionId] = useState(initialSessionId);
  const [reason, setReason] = useState("Emergency stop triggered via local dashboard.");
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<EmergencyStopResponse | null>(null);
  const [error, setError] = useState<JarvisApiError | null>(null);

  useEffect(() => {
    if (open) {
      setSessionId(initialSessionId);
      setResult(null);
      setError(null);
      setSubmitting(false);
    }
  }, [initialSessionId, open]);

  if (!open) return null;

  const canSubmit = !submitting && sessionId.trim().length > 0 && result === null;

  const handleConfirm = async () => {
    const trimmedSession = sessionId.trim();
    if (!trimmedSession || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const resp = await triggerEmergencyStop(trimmedSession, {
        reason: reason.trim() || "Emergency stop triggered via local dashboard.",
      });
      setResult(resp);
      onStopped?.(resp);
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to trigger emergency stop.",
            });
      setError(apiErr);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="emergency-stop-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/85 p-4 backdrop-blur-sm"
    >
      <div className="w-full max-w-lg rounded-2xl border border-rose-700/80 bg-slate-900 p-6 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2
              id="emergency-stop-title"
              className="text-lg font-semibold text-rose-200"
            >
              Emergency Stop
            </h2>
            <p className="mt-1 text-xs text-slate-300">
              Permanently latches emergency stop for the session, halts active execution,
              and immediately denies any pending approvals. Cannot be unlatched.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close emergency stop dialog"
            className="rounded-md px-2 py-1 text-xs text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            ✕
          </button>
        </div>

        <div className="mt-4 space-y-3">
          <div>
            <label
              htmlFor="estop-session-id"
              className="block text-xs font-medium text-slate-300"
            >
              Session ID
            </label>
            <input
              id="estop-session-id"
              type="text"
              value={sessionId}
              disabled={submitting || result !== null}
              onChange={(e) => setSessionId(e.target.value)}
              placeholder="sess-..."
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-sm text-white placeholder:text-slate-500 disabled:opacity-60"
            />
          </div>

          <div>
            <label
              htmlFor="estop-reason"
              className="block text-xs font-medium text-slate-300"
            >
              Reason
            </label>
            <input
              id="estop-reason"
              type="text"
              value={reason}
              disabled={submitting || result !== null}
              onChange={(e) => setReason(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:opacity-60"
            />
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="mt-4 rounded-xl border border-rose-700/80 bg-rose-950/50 p-3 text-xs text-rose-200"
          >
            <p className="font-semibold">
              {error.isOffline
                ? "Local FastAPI backend offline"
                : `Emergency stop failed (${error.errorCode})`}
            </p>
            <p className="mt-0.5 text-rose-300">{error.message}</p>
          </div>
        )}

        {result && (
          <div className="mt-4 space-y-2.5">
            <div
              role="status"
              className="rounded-xl border border-emerald-700/70 bg-emerald-950/50 p-3 text-xs text-emerald-200"
            >
              <p className="font-semibold">
                Live Emergency Stop LATCHED — execution halted and pending approvals denied.
              </p>
              <p className="mt-1 text-emerald-300/90">
                Session: <span className="font-mono">{result.session_id}</span> · Triggered:{" "}
                {formatUtcTime(result.triggered_at)}
              </p>
              <p className="mt-0.5 text-emerald-300/90">
                Reason: {result.reason}
              </p>
              {!result.persistence_failed && (
                <p className="mt-0.5 text-emerald-300/90">
                  {result.persisted
                    ? "Persisted to SQLite."
                    : "Will persist upon task termination."}
                </p>
              )}
            </div>

            {result.persistence_failed && (
              <div
                role="alert"
                className="rounded-xl border border-amber-600/80 bg-amber-950/50 p-3 text-xs text-amber-200"
              >
                <p className="font-semibold">
                  Audit persistence failed — live emergency stop remains active.
                </p>
                <p className="mt-0.5 text-amber-300">
                  {result.persistence_error ?? "Unable to record emergency stop in SQLite."}
                </p>
              </div>
            )}
          </div>
        )}

        <div className="mt-6 flex items-center justify-end gap-3">
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            className="rounded-lg border border-slate-700 bg-slate-800 px-4 py-2 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
          >
            {result ? "Done" : "Cancel"}
          </button>
          {!result && (
            <button
              type="button"
              disabled={!canSubmit}
              onClick={handleConfirm}
              className="rounded-lg border border-rose-500 bg-rose-600 px-4 py-2 text-xs font-semibold text-white hover:bg-rose-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {submitting
                ? "Latching stop…"
                : error
                  ? "Retry Emergency Stop"
                  : "Trigger Emergency Stop"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
