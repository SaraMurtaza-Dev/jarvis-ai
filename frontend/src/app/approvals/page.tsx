"use client";

import { useCallback } from "react";

import { ApprovalCard } from "@/components/ApprovalCard";
import { DataStateBanner, formatUtcTime } from "@/components/StatusBanners";
import { getPendingApprovals } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";

export default function ApprovalsQueuePage() {
  const fetchPending = useCallback(
    (signal: AbortSignal) => getPendingApprovals(signal),
    []
  );

  const queue = usePolling(fetchPending, {
    intervalMs: 1000,
    isEmpty: (res) => res.count === 0,
  });

  const controlsDisabled = queue.status === "stale" || queue.status === "offline";

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">
            Approval Queue
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Explicit human-in-the-loop decisions bound to exact 12-character fingerprint and target
            hash prefixes. Level 2 plans require typing literal &quot;yes&quot;.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-xs text-slate-400">
            Updated: {formatUtcTime(queue.lastUpdatedAt)}
          </span>
          <button
            type="button"
            onClick={queue.refresh}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
          >
            Refresh
          </button>
        </div>
      </div>

      {queue.status !== "success" && (
        <DataStateBanner
          status={queue.status}
          error={queue.error}
          lastUpdatedAt={queue.lastUpdatedAt}
          emptyTitle="No pending approvals"
          emptyDescription="When an active task awaits human confirmation, it will appear here automatically."
          onRetry={queue.refresh}
        />
      )}

      {queue.data && queue.data.items.length > 0 && (
        <div className="space-y-4">
          {queue.data.items.map((item) => (
            <ApprovalCard
              key={item.approval_id}
              approval={item}
              disabled={controlsDisabled}
              onResolved={() => queue.refresh()}
              onConflict={() => queue.refresh()}
            />
          ))}
        </div>
      )}
    </div>
  );
}
