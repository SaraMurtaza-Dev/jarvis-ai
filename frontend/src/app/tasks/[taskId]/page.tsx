"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { ApprovalCard } from "@/components/ApprovalCard";
import { EmergencyStopModal } from "@/components/EmergencyStopModal";
import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import { getTaskStatus } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";
import { clearActiveTaskRef, readActiveTaskRef } from "@/lib/session-ref";
import type { ApiTaskState, TaskStatusResponse } from "@/lib/types";

const TERMINAL_STATES = new Set<ApiTaskState>([
  "completed",
  "rejected",
  "aborted",
  "failed",
  "max_steps_reached",
]);

function isTerminal(data: TaskStatusResponse): boolean {
  return TERMINAL_STATES.has(data.state);
}

export default function TaskMonitorPage() {
  const params = useParams<{ taskId: string }>();
  const taskId = params?.taskId ?? "";
  const [stopModalOpen, setStopModalOpen] = useState(false);

  const fetchStatus = useCallback(
    (signal: AbortSignal) => getTaskStatus(taskId, signal),
    [taskId]
  );

  const poll = usePolling(fetchStatus, {
    intervalMs: 1000,
    enabled: Boolean(taskId),
    stopWhen: isTerminal,
  });

  const task = poll.data;
  const terminal = task ? isTerminal(task) : false;

  useEffect(() => {
    if (!taskId) return;
    const stored = readActiveTaskRef();
    if (!stored || stored.taskId !== taskId) return;
    if (terminal || poll.error?.status === 404) {
      clearActiveTaskRef();
    }
  }, [poll.error?.status, taskId, terminal]);

  const activeResult = task?.plan_result ?? task?.task_result ?? null;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <Link href="/" className="text-xs font-medium text-sky-400 hover:text-sky-300">
            ← Back to Overview
          </Link>
          <div className="mt-1 flex flex-wrap items-center gap-3">
            <h1 className="font-mono text-2xl font-semibold text-white">
              {taskId || "Task Monitor"}
            </h1>
            {task && <StatusBadge value={task.state} />}
          </div>
          {task && (
            <p className="mt-1 text-xs text-slate-400">
              Session: <span className="font-mono">{task.session_id}</span> · Level{" "}
              {task.autonomy_level} · Updated: {formatUtcTime(task.updated_at)}
            </p>
          )}
        </div>

        <div className="flex items-center gap-2">
          {task && !terminal && (
            <button
              type="button"
              onClick={() => setStopModalOpen(true)}
              className="rounded-lg border border-rose-500 bg-rose-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-rose-500"
            >
              Emergency Stop
            </button>
          )}
          <button
            type="button"
            onClick={poll.refresh}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
          >
            Refresh
          </button>
        </div>
      </div>

      {poll.status !== "success" && (
        <DataStateBanner
          status={poll.status}
          error={poll.error}
          lastUpdatedAt={poll.lastUpdatedAt}
          onRetry={poll.refresh}
        />
      )}

      {task?.persistence_failed && (
        <div
          role="alert"
          className="rounded-xl border border-amber-600/80 bg-amber-950/50 p-4 text-sm text-amber-200"
        >
          <p className="font-semibold">
            Audit persistence failed — terminal execution result preserved below
          </p>
          <p className="mt-1 text-xs text-amber-300">
            {task.persistence_error ?? "SQLite persistence failed at task termination."}
          </p>
        </div>
      )}

      {task?.pending_approval && !terminal && (
        <section className="space-y-2">
          <h2 className="text-base font-semibold text-amber-200">
            Human Approval Required
          </h2>
          <ApprovalCard
            approval={task.pending_approval}
            disabled={poll.status === "stale" || poll.status === "offline"}
            onResolved={() => poll.refresh()}
            onConflict={() => poll.refresh()}
          />
        </section>
      )}

      {task && activeResult && (
        <section className="space-y-4">
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <p className="text-xs text-slate-400">Terminal Result (Redacted)</p>
                <p className="mt-0.5 text-base font-medium text-white">
                  {activeResult.redacted_task_description}
                </p>
              </div>
              <StatusBadge value={activeResult.terminal_status} />
            </div>

            <dl className="mt-4 grid gap-4 text-xs sm:grid-cols-4">
              <div>
                <dt className="text-slate-400">Reason Code</dt>
                <dd className="mt-1 font-mono text-slate-200">{activeResult.reason_code}</dd>
              </div>
              <div>
                <dt className="text-slate-400">Steps Completed</dt>
                <dd className="mt-1 text-slate-200">
                  {activeResult.steps_completed}/{activeResult.steps_attempted}
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Tokens / Latency</dt>
                <dd className="mt-1 text-slate-200">
                  {activeResult.total_tokens} tok · {activeResult.total_latency_ms} ms
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Persisted Run</dt>
                <dd className="mt-1 font-mono text-slate-200">
                  {task.persisted_run_id ? (
                    <Link
                      href={`/audit/runs/${encodeURIComponent(task.persisted_run_id)}`}
                      className="text-sky-400 hover:underline"
                    >
                      {task.persisted_run_id}
                    </Link>
                  ) : task.persistence_failed ? (
                    "Persistence failed"
                  ) : (
                    "Not persisted"
                  )}
                </dd>
              </div>
            </dl>
            <p className="mt-3 text-xs text-slate-300">{activeResult.reason}</p>
          </div>

          <div className="space-y-3">
            <h2 className="text-base font-semibold text-white">
              Step Records ({activeResult.step_records.length})
            </h2>
            {activeResult.step_records.map((step) => (
              <div
                key={step.step_number}
                className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 text-sm"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-white">
                    Step {step.step_number}
                    {step.proposal
                      ? ` — ${step.proposal.action_type} (${step.proposal.target_app})`
                      : ""}
                  </span>
                  <StatusBadge value={step.outcome} />
                </div>
                <p className="mt-1 text-xs text-slate-300">{step.detail}</p>
              </div>
            ))}
          </div>
        </section>
      )}

      {task && (
        <EmergencyStopModal
          open={stopModalOpen}
          initialSessionId={task.session_id}
          onClose={() => setStopModalOpen(false)}
          onStopped={() => poll.refresh()}
        />
      )}
    </div>
  );
}
