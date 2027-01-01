"use client";

import Link from "next/link";
import { useCallback } from "react";

import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import { getHealth, getPendingApprovals, listRuns } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";

export default function OverviewPage() {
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

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">
            Overview
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Read-only local supervision summary backed by the loopback FastAPI control plane.
          </p>
        </div>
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
                : "Read-only queue visibility (interactive decisions arrive in Phase 4)"}
          </p>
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
            Pending Approval Snapshot (Read-Only)
          </h2>
          <span className="text-xs text-slate-400">
            Updated: {formatUtcTime(pending.lastUpdatedAt)}
          </span>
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
                  <span>Task: {item.task_id}</span>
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
