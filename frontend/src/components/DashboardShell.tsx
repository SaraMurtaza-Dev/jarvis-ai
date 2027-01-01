"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, type ReactNode } from "react";

import { getHealth, getPendingApprovals } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";

const NAV_ITEMS = [
  { href: "/", label: "Overview" },
  { href: "/health", label: "Backend Health" },
  { href: "/audit", label: "Audit History" },
] as const;

export function DashboardShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();

  const fetchHealth = useCallback((signal: AbortSignal) => getHealth(signal), []);
  const fetchPending = useCallback(
    (signal: AbortSignal) => getPendingApprovals(signal),
    []
  );

  const health = usePolling(fetchHealth, { intervalMs: 5000 });
  const pending = usePolling(fetchPending, { intervalMs: 5000 });

  const backendOnline = health.status === "success" && health.data?.status === "ok";
  const pendingCount = pending.data?.count ?? 0;

  return (
    <div className="min-h-screen bg-[#0b101b] text-slate-100">
      <header className="sticky top-0 z-20 border-b border-slate-800/90 bg-slate-950/90 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-6">
            <Link href="/" className="flex items-center gap-2.5">
              <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-sky-500/20 text-sm font-bold text-sky-300 ring-1 ring-sky-500/40">
                J
              </span>
              <div>
                <span className="block text-sm font-semibold tracking-tight text-slate-100">
                  JARVIS AI
                </span>
                <span className="block text-[11px] text-slate-400">
                  Local Supervision Console
                </span>
              </div>
            </Link>

            <nav aria-label="Primary navigation" className="flex items-center gap-1">
              {NAV_ITEMS.map((item) => {
                const active =
                  item.href === "/"
                    ? pathname === "/"
                    : pathname.startsWith(item.href);
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    className={`rounded-lg px-3 py-1.5 text-sm font-medium transition ${
                      active
                        ? "bg-slate-800 text-white"
                        : "text-slate-300 hover:bg-slate-900 hover:text-white"
                    }`}
                  >
                    {item.label}
                  </Link>
                );
              })}
            </nav>
          </div>

          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span
              data-testid="real-input-lock-badge"
              className="inline-flex items-center gap-1.5 rounded-full border border-emerald-700/60 bg-emerald-950/60 px-2.5 py-1 font-medium text-emerald-300"
            >
              <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
              REAL_INPUT_ACTIONS_ENABLED = False
            </span>

            <span
              data-testid="pending-approvals-badge"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium ${
                pendingCount > 0
                  ? "border-amber-600/70 bg-amber-950/60 text-amber-200"
                  : "border-slate-700 bg-slate-900 text-slate-300"
              }`}
            >
              Pending Approvals: {pendingCount}
            </span>

            <Link
              href="/health"
              data-testid="backend-health-badge"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium ${
                backendOnline
                  ? "border-sky-700/60 bg-sky-950/60 text-sky-300"
                  : health.status === "loading"
                    ? "border-slate-700 bg-slate-900 text-slate-400"
                    : "border-rose-700/70 bg-rose-950/60 text-rose-300"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  backendOnline
                    ? "bg-sky-400"
                    : health.status === "loading"
                      ? "bg-slate-500"
                      : "bg-rose-400"
                }`}
              />
              {backendOnline
                ? "Backend Online"
                : health.status === "loading"
                  ? "Checking Backend…"
                  : "Backend Offline"}
            </Link>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">{children}</main>
    </div>
  );
}
