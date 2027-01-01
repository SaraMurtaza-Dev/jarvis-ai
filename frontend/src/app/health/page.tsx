"use client";

import { useCallback } from "react";

import {
  DataStateBanner,
  StatusBadge,
  formatUtcTime,
} from "@/components/StatusBanners";
import { getHealth } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";

export default function HealthPage() {
  const fetchHealth = useCallback((signal: AbortSignal) => getHealth(signal), []);
  const health = usePolling(fetchHealth, { intervalMs: 5000 });

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">
            Backend Health
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Live local loopback liveness and safety-boundary verification.
          </p>
        </div>
        <button
          type="button"
          onClick={health.refresh}
          className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
        >
          Check now
        </button>
      </div>

      {health.status !== "success" && (
        <DataStateBanner
          status={health.status}
          error={health.error}
          lastUpdatedAt={health.lastUpdatedAt}
          onRetry={health.refresh}
        />
      )}

      {health.data && (
        <div className="grid gap-4 md:grid-cols-3">
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
            <p className="text-xs uppercase tracking-wider text-slate-400">
              API Status
            </p>
            <div className="mt-3">
              <StatusBadge value={health.data.status} />
            </div>
            <p className="mt-3 text-xs text-slate-400">
              Last checked: {formatUtcTime(health.lastUpdatedAt)}
            </p>
          </div>

          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
            <p className="text-xs uppercase tracking-wider text-slate-400">
              Input Automation Lock
            </p>
            <p className="mt-3 font-mono text-sm font-semibold text-emerald-300">
              real_input_actions_enabled = {String(health.data.real_input_actions_enabled)}
            </p>
            <p className="mt-2 text-xs text-slate-400">
              Real mouse clicks and keyboard typing remain hard-disabled.
            </p>
          </div>

          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
            <p className="text-xs uppercase tracking-wider text-slate-400">
              Default Autonomy Level
            </p>
            <p className="mt-3 text-lg font-semibold text-white">
              Level {health.data.autonomy_default}
            </p>
            <p className="mt-2 text-xs text-slate-400">
              Per-action human approval is mandatory by default.
            </p>
          </div>
        </div>
      )}

      <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-5 text-xs text-slate-300">
        <p className="font-semibold text-slate-100">Security &amp; Non-Authoritative Boundary</p>
        <p className="mt-1.5 leading-relaxed text-slate-400">
          All dashboard requests route through the local server-side Next.js BFF proxy on loopback.
          The local API token is never exposed to browser storage or client JavaScript, and this UI
          cannot bypass backend permission checks, consent gates, or approval ledgers.
        </p>
      </div>
    </div>
  );
}
