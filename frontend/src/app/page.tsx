"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import {
  getHealth,
  getPendingApprovals,
  getTaskStatus,
  listRuns,
} from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";
import { clearActiveTaskRef, readActiveTaskRef } from "@/lib/session-ref";
import type { ApiTaskState, TaskStatusResponse } from "@/lib/types";

const ACTIVE_STATES = new Set<ApiTaskState>([
  "queued",
  "running",
  "awaiting_approval",
]);

export default function OverviewPage() {
  const [recoveredTask, setRecoveredTask] = useState<TaskStatusResponse | null>(null);

  const fetchHealth = useCallback((signal: AbortSignal) => getHealth(signal), []);
  const fetchPending = useCallback(
    (signal: AbortSignal) => getPendingApprovals(signal),
    []
  );
  const fetchRecentRuns = useCallback(
    (signal: AbortSignal) => listRuns({ limit: 5, offset: 0 }, signal),
    []
  );

  const health = usePolling(fetchHealth, { intervalMs: 5000 });
  const pending = usePolling(fetchPending, {
    intervalMs: 5000,
    isEmpty: (res) => res.count === 0,
  });
  const recentRuns = usePolling(fetchRecentRuns, {
    intervalMs: 5000,
    isEmpty: (res) => res.count === 0,
  });

  // Verify any sessionStorage task reference against the backend before showing it as active.
  useEffect(() => {
    const ref = readActiveTaskRef();
    if (!ref) {
      setRecoveredTask(null);
      return;
    }
    const controller = new AbortController();
    getTaskStatus(ref.taskId, controller.signal)
      .then((status) => {
        if (controller.signal.aborted) return;
        if (ACTIVE_STATES.has(status.state)) {
          setRecoveredTask(status);
        } else {
          clearActiveTaskRef();
          setRecoveredTask(null);
        }
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        clearActiveTaskRef();
        setRecoveredTask(null);
      });
    return () => controller.abort();
  }, []);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">
            Overview
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Local human-supervised control plane backed by loopback FastAPI and SQLite.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Link
            href="/tasks/new"
            className="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
          >
            Submit Task
          </Link>
          <button
            type="button"
            onClick={() => {
              health.refresh();
              pending.refresh();
              recentRuns.refresh();
            }}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
          >
            Refresh all
          </button>
        </div>
      </div>

      {recoveredTask && (
        <section
          data-testid="recovered-active-task-card"
          className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-sky-700/70 bg-sky-950/30 p-4 text-sm"
        >
          <div>
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-sky-300">
                Active Task
              </span>
              <StatusBadge value={recoveredTask.state} />
            </div>
            <p className="mt-1 font-mono text-sm text-white">
              {recoveredTask.task_id}{" "}
              <span className="text-xs text-slate-400">
                (session {recoveredTask.session_id} · Level {recoveredTask.autonomy_level})
              </span>
            </p>
          </div>
          <Link
            href={`/tasks/${encodeURIComponent(recoveredTask.task_id)}`}
            className="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
          >
            Open Live Monitor →
          </Link>
        </section>
      )}

      <section className="grid gap-4 md:grid-cols-3">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-400">
            Backend Status
          </p>
          <div className="mt-2 flex items-center gap-2">
            {health.data ? (
              <StatusBadge value={health.data.status} />
            ) : (
              <StatusBadge value={health.status} />
            )}
          </div>
          <p className="mt-3 text-xs text-slate-400">
            Default autonomy: Level {health.data?.autonomy_default ?? 1} (per-action approval)
          </p>
          <p className="mt-1 text-xs text-emerald-300">
            Real input automation: Disabled (REAL_INPUT_ACTIONS_ENABLED = False)
          </p>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-400">
            Pending Approvals
          </p>
          <p className="mt-2 text-3xl font-semibold text-white">
            {pending.data?.count ?? 0}
          </p>
          <p className="mt-2 text-xs text-slate-400">
            {pending.status === "offline"
              ? "Backend unreachable"
              : pending.status === "error"
                ? `Error: ${pending.error?.errorCode}`
                : "Human confirmation required before execution"}
          </p>
          <Link
            href="/approvals"
            className="mt-3 inline-block text-xs font-medium text-sky-400 hover:text-sky-300"
          >
            Open Approval Queue →
          </Link>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <p className="text-xs font-medium uppercase tracking-wider text-slate-400">
            Recent Persisted Runs
          </p>
          <p className="mt-2 text-3xl font-semibold text-white">
            {recentRuns.data?.count ?? 0}
          </p>
          <p className="mt-2 text-xs text-slate-400">
            Last updated: {formatUtcTime(recentRuns.lastUpdatedAt)}
          </p>
          <Link
            href="/audit"
            className="mt-3 inline-block text-xs font-medium text-sky-400 hover:text-sky-300"
          >
            Open Audit History →
          </Link>
        </div>
      </section>

      {health.status !== "success" && (
        <DataStateBanner
          status={health.status}
          error={health.error}
          lastUpdatedAt={health.lastUpdatedAt}
          onRetry={health.refresh}
        />
      )}

      <section className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold text-white">
            Pending Approvals
          </h2>
          <Link
            href="/approvals"
            className="text-xs font-medium text-sky-400 hover:text-sky-300"
          >
            Review queue →
          </Link>
        </div>

        {pending.status !== "success" && (
          <DataStateBanner
            status={pending.status}
            error={pending.error}
            lastUpdatedAt={pending.lastUpdatedAt}
            emptyTitle="No pending approvals"
            emptyDescription="No action or plan approvals are currently awaiting human review."
            onRetry={pending.refresh}
          />
        )}

        {pending.data && pending.data.items.length > 0 && (
          <div className="grid gap-3 md:grid-cols-2">
            {pending.data.items.map((item) => (
              <div
                key={item.approval_id}
                className="rounded-xl border border-amber-700/50 bg-slate-900/80 p-4 text-sm"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-xs text-amber-300">
                    {item.approval_id}
                  </span>
                  <StatusBadge value={item.kind} />
                </div>
                <p className="mt-2 text-slate-100">{item.redacted_summary}</p>
                <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
                  <Link
                    href={`/tasks/${encodeURIComponent(item.task_id)}`}
                    className="text-sky-400 hover:underline"
                  >
                    Task: {item.task_id}
                  </Link>
                  <span>Target: {item.target_app}</span>
                  <span>FP: {item.fingerprint_prefix}</span>
                  <span>Hash: {item.target_hash_prefix}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold text-white">Recent Runs</h2>
          <Link
            href="/audit"
            className="text-xs font-medium text-sky-400 hover:text-sky-300"
          >
            View all runs →
          </Link>
        </div>

        {recentRuns.status !== "success" && (
          <DataStateBanner
            status={recentRuns.status}
            error={recentRuns.error}
            lastUpdatedAt={recentRuns.lastUpdatedAt}
            emptyTitle="No persisted runs yet"
            emptyDescription="Completed Level 1 and Level 2 runs persisted to SQLite will appear here."
            onRetry={recentRuns.refresh}
          />
        )}

        {recentRuns.data && recentRuns.data.items.length > 0 && (
          <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
            <table className="min-w-full divide-y divide-slate-800 text-left text-sm">
              <thead className="bg-slate-950/60 text-xs uppercase text-slate-400">
                <tr>
                  <th className="px-4 py-3">Run ID</th>
                  <th className="px-4 py-3">Task</th>
                  <th className="px-4 py-3">Level</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3">Finished</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80">
                {recentRuns.data.items.map((run) => (
                  <tr key={run.run_id} className="hover:bg-slate-800/40">
                    <td className="px-4 py-3 font-mono text-xs">
                      <Link
                        href={`/audit/runs/${encodeURIComponent(run.run_id)}`}
                        className="text-sky-400 hover:underline"
                      >
                        {run.run_id}
                      </Link>
                    </td>
                    <td className="px-4 py-3 text-slate-200">
                      <div className="font-medium">{run.task_id}</div>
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
                    <td className="px-4 py-3 text-xs text-slate-400">
                      {formatUtcTime(run.finished_at)}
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
