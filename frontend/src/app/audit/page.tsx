"use client";

import Link from "next/link";
import { useCallback, useState } from "react";

import { ConfirmModal } from "@/components/ConfirmModal";
import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import {
  JarvisApiError,
  deleteSession,
  getSession,
  listAuditEvents,
  listRuns,
  purgeRetention,
} from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";
import type {
  LoopStage,
  PurgeResult,
  StoredSessionRecord,
  TaskRunStatus,
  UiDataStatus,
} from "@/lib/types";

type AuditTab = "runs" | "events" | "session";

const TERMINAL_STATUSES: readonly TaskRunStatus[] = [
  "completed",
  "rejected",
  "aborted",
  "failed",
  "max_steps_reached",
];

const LOOP_STAGES: readonly LoopStage[] = [
  "pre_step",
  "observe",
  "propose",
  "validate",
  "approve",
  "act",
  "verify",
  "terminate",
];

export default function AuditHistoryPage() {
  const [tab, setTab] = useState<AuditTab>("runs");

  // Runs filters
  const [runSessionFilter, setRunSessionFilter] = useState("");
  const [runTaskFilter, setRunTaskFilter] = useState("");
  const [runStatusFilter, setRunStatusFilter] = useState<TaskRunStatus | "">("");

  // Events filters
  const [eventRunFilter, setEventRunFilter] = useState("");
  const [eventSessionFilter, setEventSessionFilter] = useState("");
  const [eventStageFilter, setEventStageFilter] = useState<LoopStage | "">("");

  // Session lookup state (on-demand)
  const [sessionQuery, setSessionQuery] = useState("");
  const [sessionStatus, setSessionStatus] = useState<UiDataStatus>("empty");
  const [sessionRecord, setSessionRecord] = useState<StoredSessionRecord | null>(null);
  const [sessionError, setSessionError] = useState<JarvisApiError | null>(null);

  // Retention purge modal state
  const [purgeModalOpen, setPurgeModalOpen] = useState(false);
  const [purging, setPurging] = useState(false);
  const [purgeResult, setPurgeResult] = useState<PurgeResult | null>(null);
  const [purgeError, setPurgeError] = useState<JarvisApiError | null>(null);

  // Delete session modal state
  const [deleteSessionOpen, setDeleteSessionOpen] = useState(false);
  const [deletingSession, setDeletingSession] = useState(false);
  const [deletedSessionId, setDeletedSessionId] = useState<string | null>(null);
  const [deleteSessionError, setDeleteSessionError] = useState<JarvisApiError | null>(null);

  const fetchRuns = useCallback(
    (signal: AbortSignal) =>
      listRuns(
        {
          session_id: runSessionFilter || undefined,
          task_id: runTaskFilter || undefined,
          terminal_status: runStatusFilter || undefined,
          limit: 50,
          offset: 0,
        },
        signal
      ),
    [runSessionFilter, runStatusFilter, runTaskFilter]
  );

  const fetchEvents = useCallback(
    (signal: AbortSignal) =>
      listAuditEvents(
        {
          run_id: eventRunFilter || undefined,
          session_id: eventSessionFilter || undefined,
          stage: eventStageFilter || undefined,
          limit: 100,
          offset: 0,
        },
        signal
      ),
    [eventRunFilter, eventSessionFilter, eventStageFilter]
  );

  const runs = usePolling(fetchRuns, {
    intervalMs: 0,
    enabled: tab === "runs",
    isEmpty: (res) => res.count === 0,
  });

  const events = usePolling(fetchEvents, {
    intervalMs: 0,
    enabled: tab === "events",
    isEmpty: (res) => res.count === 0,
  });

  const handleSessionLookup = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = sessionQuery.trim();
    setDeletedSessionId(null);
    setDeleteSessionError(null);
    if (!trimmed) {
      setSessionRecord(null);
      setSessionError(null);
      setSessionStatus("empty");
      return;
    }
    setSessionStatus("loading");
    setSessionError(null);
    try {
      const rec = await getSession(trimmed);
      setSessionRecord(rec);
      setSessionStatus("success");
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to load session.",
            });
      setSessionRecord(null);
      setSessionError(apiErr);
      setSessionStatus(apiErr.isOffline ? "offline" : "error");
    }
  };

  const handleConfirmPurge = async () => {
    if (purging) return;
    setPurging(true);
    setPurgeError(null);
    setPurgeResult(null);
    try {
      const res = await purgeRetention();
      setPurgeResult(res);
      setPurgeModalOpen(false);
      runs.refresh();
      events.refresh();
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Retention purge failed.",
            });
      setPurgeError(apiErr);
      setPurgeModalOpen(false);
    } finally {
      setPurging(false);
    }
  };

  const handleConfirmDeleteSession = async () => {
    if (!sessionRecord || deletingSession) return;
    const targetId = sessionRecord.session_id;
    setDeletingSession(true);
    setDeleteSessionError(null);
    try {
      await deleteSession(targetId);
      setDeleteSessionOpen(false);
      setSessionRecord(null);
      setSessionStatus("empty");
      setDeletedSessionId(targetId);
      runs.refresh();
      events.refresh();
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: "Failed to delete session.",
            });
      setDeleteSessionError(apiErr);
      setDeleteSessionOpen(false);
    } finally {
      setDeletingSession(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">
            Audit History
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Inspect redacted SQLite runs, audit events, and session metadata. Historical memory is
            non-authoritative and cannot restore approvals.
          </p>
        </div>
        <button
          type="button"
          disabled={purging}
          onClick={() => {
            setPurgeError(null);
            setPurgeModalOpen(true);
          }}
          className="rounded-lg border border-amber-700/70 bg-amber-950/50 px-3.5 py-1.5 text-xs font-semibold text-amber-200 hover:bg-amber-900/60 disabled:opacity-50"
        >
          Purge Expired Records
        </button>
      </div>

      {purgeResult && (
        <div
          role="status"
          className="rounded-xl border border-emerald-700/70 bg-emerald-950/40 p-4 text-xs text-emerald-200"
        >
          Retention purge completed at {formatUtcTime(purgeResult.purged_at)}: deleted{" "}
          <span className="font-semibold">{purgeResult.runs_deleted}</span> expired run(s) and{" "}
          <span className="font-semibold">{purgeResult.sessions_deleted}</span> orphaned session(s).
        </div>
      )}

      {purgeError && (
        <div
          role="alert"
          className="rounded-xl border border-rose-700/80 bg-rose-950/50 p-4 text-xs text-rose-200"
        >
          <span className="font-semibold">
            {purgeError.isOffline
              ? "Backend offline"
              : `Retention purge failed (${purgeError.errorCode})`}
            :
          </span>{" "}
          {purgeError.message}
        </div>
      )}

      <div className="flex flex-wrap gap-2 border-b border-slate-800 pb-3">
        {(
          [
            { id: "runs", label: "Persisted Runs" },
            { id: "events", label: "Audit Events" },
            { id: "session", label: "Session Lookup" },
          ] as const
        ).map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setTab(t.id)}
            className={`rounded-lg px-3.5 py-1.5 text-sm font-medium transition ${
              tab === t.id
                ? "bg-sky-600 text-white"
                : "bg-slate-900 text-slate-300 hover:bg-slate-800"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === "runs" && (
        <div className="space-y-4">
          <div className="grid gap-3 rounded-xl border border-slate-800 bg-slate-900/60 p-4 sm:grid-cols-4">
            <input
              type="text"
              value={runSessionFilter}
              onChange={(e) => setRunSessionFilter(e.target.value)}
              placeholder="Filter by session_id"
              aria-label="Filter runs by session_id"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100 placeholder:text-slate-500"
            />
            <input
              type="text"
              value={runTaskFilter}
              onChange={(e) => setRunTaskFilter(e.target.value)}
              placeholder="Filter by task_id"
              aria-label="Filter runs by task_id"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100 placeholder:text-slate-500"
            />
            <select
              value={runStatusFilter}
              onChange={(e) => setRunStatusFilter(e.target.value as TaskRunStatus | "")}
              aria-label="Filter runs by terminal status"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100"
            >
              <option value="">All statuses</option>
              {TERMINAL_STATUSES.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={runs.refresh}
              className="rounded-lg bg-slate-800 px-3 py-1.5 text-sm font-medium text-white hover:bg-slate-700"
            >
              Apply &amp; Refresh
            </button>
          </div>

          {runs.status !== "success" && (
            <DataStateBanner
              status={runs.status}
              error={runs.error}
              lastUpdatedAt={runs.lastUpdatedAt}
              emptyTitle="No matching runs"
              emptyDescription="No persisted runs match the current filters."
              onRetry={runs.refresh}
            />
          )}

          {runs.data && runs.data.items.length > 0 && (
            <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
              <table className="min-w-full divide-y divide-slate-800 text-left text-sm">
                <thead className="bg-slate-950/60 text-xs uppercase text-slate-400">
                  <tr>
                    <th className="px-4 py-3">Run ID</th>
                    <th className="px-4 py-3">Session / Task</th>
                    <th className="px-4 py-3">Level</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3">Steps</th>
                    <th className="px-4 py-3">Finished</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80">
                  {runs.data.items.map((run) => (
                    <tr key={run.run_id} className="hover:bg-slate-800/40">
                      <td className="px-4 py-3 font-mono text-xs">
                        <Link
                          href={`/audit/runs/${encodeURIComponent(run.run_id)}`}
                          className="text-sky-400 hover:underline"
                        >
                          {run.run_id}
                        </Link>
                      </td>
                      <td className="px-4 py-3">
                        <div className="text-xs font-mono text-slate-400">
                          {run.session_id}
                        </div>
                        <div className="font-medium text-slate-100">{run.task_id}</div>
                        <div className="text-xs text-slate-400">
                          {run.redacted_task_description}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-xs text-slate-300">
                        L{run.autonomy_level}
                      </td>
                      <td className="px-4 py-3">
                        <StatusBadge value={run.terminal_status} />
                      </td>
                      <td className="px-4 py-3 text-xs text-slate-300">
                        {run.steps_completed}/{run.steps_attempted}
                      </td>
                      <td className="px-4 py-3 text-xs text-slate-400">
                        {formatUtcTime(run.finished_at)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {tab === "events" && (
        <div className="space-y-4">
          <div className="grid gap-3 rounded-xl border border-slate-800 bg-slate-900/60 p-4 sm:grid-cols-4">
            <input
              type="text"
              value={eventRunFilter}
              onChange={(e) => setEventRunFilter(e.target.value)}
              placeholder="Filter by run_id"
              aria-label="Filter events by run_id"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100 placeholder:text-slate-500"
            />
            <input
              type="text"
              value={eventSessionFilter}
              onChange={(e) => setEventSessionFilter(e.target.value)}
              placeholder="Filter by session_id"
              aria-label="Filter events by session_id"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100 placeholder:text-slate-500"
            />
            <select
              value={eventStageFilter}
              onChange={(e) => setEventStageFilter(e.target.value as LoopStage | "")}
              aria-label="Filter events by stage"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100"
            >
              <option value="">All stages</option>
              {LOOP_STAGES.map((st) => (
                <option key={st} value={st}>
                  {st}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={events.refresh}
              className="rounded-lg bg-slate-800 px-3 py-1.5 text-sm font-medium text-white hover:bg-slate-700"
            >
              Apply &amp; Refresh
            </button>
          </div>

          {events.status !== "success" && (
            <DataStateBanner
              status={events.status}
              error={events.error}
              lastUpdatedAt={events.lastUpdatedAt}
              emptyTitle="No matching audit events"
              emptyDescription="No redacted audit events match the selected filters."
              onRetry={events.refresh}
            />
          )}

          {events.data && events.data.items.length > 0 && (
            <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
              <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
                <thead className="bg-slate-950/60 uppercase text-slate-400">
                  <tr>
                    <th className="px-4 py-3">Time</th>
                    <th className="px-4 py-3">Stage</th>
                    <th className="px-4 py-3">Step</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3">Target</th>
                    <th className="px-4 py-3">Detail</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80">
                  {events.data.items.map((ev, idx) => (
                    <tr key={`${ev.task_id}-${ev.step_number}-${ev.stage}-${idx}`}>
                      <td className="px-4 py-2.5 text-slate-400">
                        {formatUtcTime(ev.recorded_at)}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-sky-300">{ev.stage}</td>
                      <td className="px-4 py-2.5 text-slate-300">{ev.step_number}</td>
                      <td className="px-4 py-2.5">
                        <StatusBadge value={ev.status} />
                      </td>
                      <td className="px-4 py-2.5 text-slate-300">
                        {ev.target_app ?? "—"}
                      </td>
                      <td className="px-4 py-2.5 text-slate-200">{ev.detail || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {tab === "session" && (
        <div className="space-y-4">
          <form
            onSubmit={handleSessionLookup}
            className="flex flex-wrap gap-3 rounded-xl border border-slate-800 bg-slate-900/60 p-4"
          >
            <input
              type="text"
              value={sessionQuery}
              onChange={(e) => setSessionQuery(e.target.value)}
              placeholder="Enter session_id (e.g. sess-m9-1)"
              aria-label="Session ID"
              className="min-w-64 flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100 placeholder:text-slate-500"
            />
            <button
              type="submit"
              className="rounded-lg bg-sky-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-sky-500"
            >
              Inspect Session
            </button>
          </form>

          {sessionStatus !== "success" && (
            <DataStateBanner
              status={sessionStatus}
              error={sessionError}
              lastUpdatedAt={null}
              emptyTitle="Enter a session ID"
              emptyDescription="Look up a persisted session record from SQLite to inspect authorization and emergency-stop status."
            />
          )}

          {deletedSessionId && (
            <div
              role="status"
              className="rounded-xl border border-emerald-700/70 bg-emerald-950/40 p-4 text-xs text-emerald-200"
            >
              Session <span className="font-mono font-semibold">{deletedSessionId}</span> and its
              associated runs were deleted.
            </div>
          )}

          {deleteSessionError && (
            <div
              role="alert"
              className="rounded-xl border border-rose-700/80 bg-rose-950/50 p-4 text-xs text-rose-200"
            >
              <span className="font-semibold">
                {deleteSessionError.isOffline
                  ? "Backend offline"
                  : `Delete session failed (${deleteSessionError.errorCode})`}
                :
              </span>{" "}
              {deleteSessionError.message}
            </div>
          )}

          {sessionRecord && (
            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 text-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <h2 className="font-mono text-base font-semibold text-white">
                    {sessionRecord.session_id}
                  </h2>
                  <StatusBadge
                    value={
                      sessionRecord.emergency_stop_triggered ? "emergency_stop" : "active"
                    }
                  />
                </div>
                <button
                  type="button"
                  disabled={deletingSession}
                  onClick={() => {
                    setDeleteSessionError(null);
                    setDeleteSessionOpen(true);
                  }}
                  className="rounded-lg border border-rose-700/80 bg-rose-950/60 px-3 py-1.5 text-xs font-semibold text-rose-200 hover:bg-rose-900/70 disabled:opacity-50"
                >
                  Delete Session
                </button>
              </div>
              <dl className="mt-4 grid gap-3 sm:grid-cols-2">
                <div>
                  <dt className="text-xs text-slate-400">Authorized By</dt>
                  <dd className="mt-0.5 text-slate-100">{sessionRecord.authorized_by}</dd>
                </div>
                <div>
                  <dt className="text-xs text-slate-400">Created At</dt>
                  <dd className="mt-0.5 text-slate-100">
                    {formatUtcTime(sessionRecord.created_at)}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-slate-400">Retention Expires At</dt>
                  <dd className="mt-0.5 text-slate-100">
                    {formatUtcTime(sessionRecord.expires_at)}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-slate-400">Emergency Stop Reason</dt>
                  <dd className="mt-0.5 text-slate-100">
                    {sessionRecord.emergency_stop_reason ?? "Not triggered"}
                  </dd>
                </div>
              </dl>
            </div>
          )}
        </div>
      )}

      <ConfirmModal
        open={purgeModalOpen}
        title="Purge Expired Audit Records"
        tone="warning"
        confirmLabel="Purge Expired Records"
        busy={purging}
        description={
          <div className="space-y-2">
            <p>
              Delete expired task runs (cascading to step records and audit events) and orphaned
              expired sessions from local SQLite.
            </p>
            <p className="text-xs text-amber-300">
              Note: SQLite WAL checkpointing and incremental vacuum perform standard database
              storage cleanup and are not guaranteed forensic erasure on APFS/SSD media.
            </p>
          </div>
        }
        onConfirm={() => void handleConfirmPurge()}
        onCancel={() => setPurgeModalOpen(false)}
      />

      <ConfirmModal
        open={deleteSessionOpen && sessionRecord !== null}
        title="Delete Session"
        tone="danger"
        confirmLabel="Confirm Delete Session"
        busy={deletingSession}
        description={
          <div className="space-y-2">
            <p>
              Permanently delete session{" "}
              <span className="font-mono font-semibold text-white">
                {sessionRecord?.session_id}
              </span>{" "}
              from local SQLite?
            </p>
            <p className="text-xs text-rose-300">
              Warning: Deleting this session cascades and permanently removes all persisted task
              runs, step records, and audit events linked to this session.
            </p>
          </div>
        }
        onConfirm={() => void handleConfirmDeleteSession()}
        onCancel={() => setDeleteSessionOpen(false)}
      />
    </div>
  );
}
