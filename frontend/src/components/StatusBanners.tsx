"use client";

import type { JarvisApiError } from "@/lib/api-client";
import type { UiDataStatus } from "@/lib/types";

export function formatUtcTime(isoOrDate: string | Date | null): string {
  if (!isoOrDate) return "—";
  const d = typeof isoOrDate === "string" ? new Date(isoOrDate) : isoOrDate;
  if (Number.isNaN(d.getTime())) return String(isoOrDate);
  return d.toISOString().replace("T", " ").replace("Z", " UTC");
}

export function StatusBadge({ value }: { value: string }) {
  const lower = value.toLowerCase();
  let tone = "bg-slate-800 text-slate-200 border-slate-700";
  if (lower === "completed" || lower === "ok" || lower === "approved") {
    tone = "bg-emerald-950/80 text-emerald-300 border-emerald-700/60";
  } else if (lower === "awaiting_approval" || lower === "running" || lower === "queued") {
    tone = "bg-sky-950/80 text-sky-300 border-sky-700/60";
  } else if (lower === "aborted" || lower === "rejected" || lower === "denied" || lower === "failed") {
    tone = "bg-rose-950/80 text-rose-300 border-rose-700/60";
  } else if (lower === "max_steps_reached" || lower === "expired" || lower === "stale") {
    tone = "bg-amber-950/80 text-amber-300 border-amber-700/60";
  }
  return (
    <span
      className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium uppercase tracking-wide ${tone}`}
    >
      {value}
    </span>
  );
}

export function DataStateBanner({
  status,
  error,
  lastUpdatedAt,
  emptyTitle = "No records found",
  emptyDescription = "There are no items matching the current view.",
  onRetry,
}: {
  status: UiDataStatus;
  error: JarvisApiError | null;
  lastUpdatedAt: Date | null;
  emptyTitle?: string;
  emptyDescription?: string;
  onRetry?: () => void;
}) {
  if (status === "loading") {
    return (
      <div
        role="status"
        aria-live="polite"
        className="rounded-xl border border-slate-800 bg-slate-900/70 p-6 text-sm text-slate-300"
      >
        Loading data from local JARVIS control plane…
      </div>
    );
  }

  if (status === "offline") {
    return (
      <div
        role="alert"
        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-700/70 bg-amber-950/40 p-4 text-sm text-amber-200"
      >
        <div>
          <p className="font-semibold">Local FastAPI backend offline</p>
          <p className="text-xs text-amber-300/90">
            {error?.message ?? "Unable to connect to the local loopback backend."}
          </p>
        </div>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-lg border border-amber-600/70 bg-amber-900/50 px-3 py-1.5 text-xs font-medium text-amber-100 hover:bg-amber-800/60"
          >
            Retry now
          </button>
        )}
      </div>
    );
  }

  if (status === "error") {
    return (
      <div
        role="alert"
        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-rose-700/70 bg-rose-950/40 p-4 text-sm text-rose-200"
      >
        <div>
          <p className="font-semibold">
            API Error{error?.errorCode ? ` (${error.errorCode})` : ""}
          </p>
          <p className="text-xs text-rose-300/90">
            {error?.message ?? "An unexpected error occurred."}
          </p>
        </div>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-lg border border-rose-600/70 bg-rose-900/50 px-3 py-1.5 text-xs font-medium text-rose-100 hover:bg-rose-800/60"
          >
            Retry
          </button>
        )}
      </div>
    );
  }

  if (status === "stale") {
    return (
      <div
        role="status"
        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-700/60 bg-amber-950/30 px-4 py-3 text-xs text-amber-200"
      >
        <span>
          Data may be stale — last updated {formatUtcTime(lastUpdatedAt)}.{" "}
          {error?.message ? `(${error.errorCode}: ${error.message})` : ""}
        </span>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-md border border-amber-600/60 bg-amber-900/40 px-2.5 py-1 text-xs font-medium text-amber-100 hover:bg-amber-800/50"
          >
            Refresh
          </button>
        )}
      </div>
    );
  }

  if (status === "empty") {
    return (
      <div className="rounded-xl border border-dashed border-slate-700 bg-slate-900/40 p-8 text-center">
        <p className="text-sm font-medium text-slate-200">{emptyTitle}</p>
        <p className="mt-1 text-xs text-slate-400">{emptyDescription}</p>
      </div>
    );
  }

  return null;
}
