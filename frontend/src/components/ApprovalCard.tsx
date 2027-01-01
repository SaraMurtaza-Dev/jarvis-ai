"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { StatusBadge, formatUtcTime } from "@/components/StatusBanners";
import { JarvisApiError, submitApprovalDecision } from "@/lib/api-client";
import type {
  ApprovalDecisionAckResponse,
  PendingApprovalView,
} from "@/lib/types";

export interface ApprovalCardProps {
  readonly approval: PendingApprovalView;
  readonly disabled?: boolean;
  readonly onResolved?: (ack: ApprovalDecisionAckResponse) => void;
  readonly onConflict?: (err: JarvisApiError) => void;
}

export function ApprovalCard({
  approval,
  disabled = false,
  onResolved,
  onConflict,
}: ApprovalCardProps) {
  const [confirmText, setConfirmText] = useState("");
  const [denyReason, setDenyReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<JarvisApiError | null>(null);
  const [ack, setAck] = useState<ApprovalDecisionAckResponse | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const expiresMs = Date.parse(approval.expires_at);
  const remainingSec = Number.isNaN(expiresMs)
    ? 0
    : Math.max(0, Math.ceil((expiresMs - nowMs) / 1000));
  const isExpired = !Number.isNaN(expiresMs) && nowMs >= expiresMs;

  useEffect(() => {
    if (isExpired || ack !== null) return;
    const id = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(id);
  }, [ack, isExpired]);

  const requiresYes = approval.requires_explicit_yes;
  const yesSatisfied = !requiresYes || confirmText.trim().toLowerCase() === "yes";
  const buttonsLocked = disabled || submitting || isExpired || ack !== null;

  const handleDecision = async (decision: "approve" | "deny") => {
    if (buttonsLocked) return;
    if (decision === "approve" && !yesSatisfied) return;

    setSubmitting(true);
    setError(null);
    try {
      const resp = await submitApprovalDecision(approval.approval_id, {
        decision,
        fingerprint_prefix: approval.fingerprint_prefix,
        target_hash_prefix: approval.target_hash_prefix,
        confirm_text:
          decision === "approve" && requiresYes ? confirmText.trim() : undefined,
        reason: decision === "deny" ? denyReason.trim() : "",
      });
      setAck(resp);
      onResolved?.(resp);
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to submit approval decision.",
            });
      setError(apiErr);
      if (apiErr.status === 409) {
        onConflict?.(apiErr);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <article
      data-testid={`approval-card-${approval.approval_id}`}
      className="rounded-xl border border-amber-700/60 bg-slate-900/80 p-5 text-sm shadow"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="font-mono text-xs font-semibold text-amber-300">
            {approval.approval_id}
          </span>
          <StatusBadge value={approval.kind} />
          <StatusBadge value={approval.risk_tier} />
          {isExpired && <StatusBadge value="expired" />}
        </div>
        <span className="text-xs text-slate-400">
          {isExpired ? "Expired" : `Expires in ${remainingSec}s`} ({formatUtcTime(approval.expires_at)})
        </span>
      </div>

      <p className="mt-3 text-base font-medium text-white">
        {approval.redacted_summary}
      </p>

      <dl className="mt-3 grid gap-2 rounded-lg border border-slate-800 bg-slate-950/60 p-3 text-xs sm:grid-cols-3">
        <div>
          <dt className="text-slate-400">Task / Step</dt>
          <dd className="mt-0.5 font-mono text-slate-200">
            <Link
              href={`/tasks/${encodeURIComponent(approval.task_id)}`}
              className="text-sky-400 hover:underline"
            >
              {approval.task_id}
            </Link>{" "}
            · Step {approval.step_number}
          </dd>
        </div>
        <div>
          <dt className="text-slate-400">Target App / Window</dt>
          <dd className="mt-0.5 text-slate-200">
            {approval.target_app} ({approval.window_id})
          </dd>
        </div>
        <div>
          <dt className="text-slate-400">Binding Prefixes (12-char)</dt>
          <dd className="mt-0.5 font-mono text-slate-200">
            FP: {approval.fingerprint_prefix} · Hash: {approval.target_hash_prefix}
          </dd>
        </div>
      </dl>

      {requiresYes && !ack && (
        <div className="mt-3">
          <label
            htmlFor={`confirm-yes-${approval.approval_id}`}
            className="block text-xs font-medium text-amber-200"
          >
            Explicit confirmation required: type <span className="font-mono font-bold">yes</span>{" "}
            to approve this {approval.kind === "plan" ? "Level 2 bounded plan" : "elevated action"}
          </label>
          <input
            id={`confirm-yes-${approval.approval_id}`}
            type="text"
            value={confirmText}
            disabled={buttonsLocked}
            onChange={(e) => setConfirmText(e.target.value)}
            placeholder="Type yes to enable Approve"
            className="mt-1 w-full max-w-xs rounded-lg border border-amber-700/60 bg-slate-950 px-3 py-1.5 font-mono text-xs text-white placeholder:text-slate-500 disabled:opacity-50"
          />
        </div>
      )}

      {!ack && (
        <div className="mt-3">
          <input
            type="text"
            value={denyReason}
            disabled={buttonsLocked}
            onChange={(e) => setDenyReason(e.target.value)}
            placeholder="Optional denial reason"
            aria-label="Optional denial reason"
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 disabled:opacity-50"
          />
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="mt-3 rounded-lg border border-rose-700/80 bg-rose-950/50 p-3 text-xs text-rose-200"
        >
          <span className="font-semibold">{error.errorCode}:</span> {error.message}
        </div>
      )}

      {ack && (
        <div
          role="status"
          className="mt-3 rounded-lg border border-emerald-700/60 bg-emerald-950/40 p-3 text-xs text-emerald-200"
        >
          Decision recorded: <span className="font-semibold uppercase">{ack.status}</span> at{" "}
          {formatUtcTime(ack.decided_at)}.
        </div>
      )}

      {!ack && (
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <button
            type="button"
            disabled={buttonsLocked || !yesSatisfied}
            onClick={() => void handleDecision("approve")}
            className="rounded-lg border border-emerald-600 bg-emerald-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting ? "Submitting…" : "Approve"}
          </button>
          <button
            type="button"
            disabled={buttonsLocked}
            onClick={() => void handleDecision("deny")}
            className="rounded-lg border border-rose-600/80 bg-rose-950/60 px-4 py-1.5 text-xs font-semibold text-rose-200 hover:bg-rose-900/70 disabled:cursor-not-allowed disabled:opacity-50"
          >
            Deny
          </button>
        </div>
      )}
    </article>
  );
}
