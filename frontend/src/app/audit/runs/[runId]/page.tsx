"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useState } from "react";

import { ConfirmModal } from "@/components/ConfirmModal";
import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import { JarvisApiError, deleteRun, getRun } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";

export default function RunDetailPage() {
  const params = useParams<{ runId: string }>();
  const router = useRouter();
  const runId = params?.runId ?? "";

  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<JarvisApiError | null>(null);

  const fetchRun = useCallback(
    (signal: AbortSignal) => getRun(runId, signal),
    [runId]
  );

  const run = usePolling(fetchRun, {
    intervalMs: 0,
    enabled: Boolean(runId),
  });

  const detail = run.data;

  const handleConfirmDelete = async () => {
    if (!runId || deleting) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await deleteRun(runId);
      setDeleteOpen(false);
      router.push("/audit");
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to delete run.",
            });
      setDeleteError(apiErr);
      setDeleteOpen(false);
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <Link
            href="/audit"
            className="text-xs font-medium text-sky-400 hover:text-sky-300"
          >
            ← Back to Audit History
          </Link>
          <h1 className="mt-1 font-mono text-2xl font-semibold text-white">
            {runId || "Run Detail"}
          </h1>
        </div>
        <div className="flex items-center gap-2">
          {detail && (
            <button
              type="button"
              disabled={deleting}
              onClick={() => {
                setDeleteError(null);
                setDeleteOpen(true);
              }}
              className="rounded-lg border border-rose-700/80 bg-rose-950/60 px-3 py-1.5 text-xs font-semibold text-rose-200 hover:bg-rose-900/70 disabled:opacity-50"
            >
              Delete Run
            </button>
          )}
          <button
            type="button"
            onClick={run.refresh}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
          >
            Refresh
          </button>
        </div>
      </div>

      {deleteError && (
        <div
          role="alert"
          className="rounded-xl border border-rose-700/80 bg-rose-950/50 p-4 text-xs text-rose-200"
        >
          <span className="font-semibold">
            {deleteError.isOffline
              ? "Backend offline"
              : `Delete run failed (${deleteError.errorCode})`}
            :
          </span>{" "}
          {deleteError.message}
        </div>
      )}

      {run.status !== "success" && (
        <DataStateBanner
          status={run.status}
          error={run.error}
          lastUpdatedAt={run.lastUpdatedAt}
          onRetry={run.refresh}
        />
      )}

      {detail && (
        <>
          <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <p className="text-xs text-slate-400">Task Description (Redacted)</p>
                <p className="mt-0.5 text-base font-medium text-white">
                  {detail.summary.redacted_task_description}
                </p>
              </div>
              <StatusBadge value={detail.summary.terminal_status} />
            </div>

            <dl className="mt-4 grid gap-4 text-xs sm:grid-cols-4">
              <div>
                <dt className="text-slate-400">Session ID</dt>
                <dd className="mt-1 font-mono text-slate-200">{detail.summary.session_id}</dd>
              </div>
              <div>
                <dt className="text-slate-400">Task ID</dt>
                <dd className="mt-1 font-mono text-slate-200">{detail.summary.task_id}</dd>
              </div>
              <div>
                <dt className="text-slate-400">Autonomy / Reason Code</dt>
                <dd className="mt-1 text-slate-200">
                  Level {detail.summary.autonomy_level} · {detail.summary.reason_code}
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Steps / Tokens / Latency</dt>
                <dd className="mt-1 text-slate-200">
                  {detail.summary.steps_completed}/{detail.summary.steps_attempted} steps ·{" "}
                  {detail.summary.total_tokens} tok · {detail.summary.total_latency_ms} ms
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Started</dt>
                <dd className="mt-1 text-slate-200">
                  {formatUtcTime(detail.summary.started_at)}
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Finished</dt>
                <dd className="mt-1 text-slate-200">
                  {formatUtcTime(detail.summary.finished_at)}
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Retention Expires</dt>
                <dd className="mt-1 text-slate-200">
                  {formatUtcTime(detail.summary.expires_at)}
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Reason</dt>
                <dd className="mt-1 text-slate-200">{detail.summary.reason || "—"}</dd>
              </div>
            </dl>
          </section>

          <section className="space-y-3">
            <h2 className="text-base font-semibold text-white">
              Step Records ({detail.step_records.length})
            </h2>
            {detail.step_records.length === 0 ? (
              <p className="rounded-xl border border-dashed border-slate-800 p-4 text-xs text-slate-400">
                No steps were attempted in this run.
              </p>
            ) : (
              <div className="space-y-3">
                {detail.step_records.map((step) => (
                  <div
                    key={step.step_number}
                    className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 text-sm"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-white">
                        Step {step.step_number}
                        {step.proposal
                          ? ` — ${step.proposal.action_type} (${step.proposal.target_app})`
                          : ""}
                      </span>
                      <StatusBadge value={step.outcome} />
                    </div>
                    <p className="mt-1.5 text-xs text-slate-300">{step.detail}</p>
                    <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
                      <span>Duration: {step.duration_ms} ms</span>
                      {step.proposal && (
                        <span>FP: {step.proposal.proposal_fingerprint_prefix}</span>
                      )}
                      {step.pre_target && (
                        <span>Pre-Hash: {step.pre_target.screen_state_hash_prefix}</span>
                      )}
                      {step.approval && <span>Approval: {step.approval.status}</span>}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="space-y-3">
            <h2 className="text-base font-semibold text-white">
              Audit Events ({detail.audit_events.length})
            </h2>
            <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
              <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
                <thead className="bg-slate-950/60 uppercase text-slate-400">
                  <tr>
                    <th className="px-4 py-3">Time</th>
                    <th className="px-4 py-3">Stage</th>
                    <th className="px-4 py-3">Step</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3">Detail</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80">
                  {detail.audit_events.map((ev, idx) => (
                    <tr key={`${ev.stage}-${ev.step_number}-${idx}`}>
                      <td className="px-4 py-2.5 text-slate-400">
                        {formatUtcTime(ev.recorded_at)}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-sky-300">{ev.stage}</td>
                      <td className="px-4 py-2.5 text-slate-300">{ev.step_number}</td>
                      <td className="px-4 py-2.5">
                        <StatusBadge value={ev.status} />
                      </td>
                      <td className="px-4 py-2.5 text-slate-200">{ev.detail || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      <ConfirmModal
        open={deleteOpen}
        title="Delete Persisted Run"
        tone="danger"
        confirmLabel="Confirm Delete Run"
        busy={deleting}
        description={
          <p>
            Permanently delete run{" "}
            <span className="font-mono font-semibold text-white">{runId}</span> (and its
            associated step records and audit events) from local SQLite?
          </p>
        }
        onConfirm={() => void handleConfirmDelete()}
        onCancel={() => setDeleteOpen(false)}
      />
    </div>
  );
}
