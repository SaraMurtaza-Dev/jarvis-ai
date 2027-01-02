"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, useEffect, useState, type ReactNode } from "react";

import { EmergencyStopModal } from "@/components/EmergencyStopModal";
import {
  getHealth,
  getPendingApprovals,
  getVoiceStatus,
} from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";
import { readActiveTaskRef } from "@/lib/session-ref";
import type { VoiceSessionSnapshot } from "@/lib/types";
import {
  abortActiveLocalRecording,
  getLocalVoiceRecordingState,
  subscribeLocalVoiceRecordingState,
  type LocalVoiceRecordingState,
} from "@/lib/voice-recording-state";

const NAV_ITEMS = [
  { href: "/", label: "Overview" },
  { href: "/tasks/new", label: "Submit Task" },
  { href: "/approvals", label: "Approvals" },
  { href: "/voice", label: "Voice" },
  { href: "/health", label: "Backend Health" },
  { href: "/audit", label: "Audit History" },
] as const;

function resolveVoiceBadge(
  status: string,
  data: VoiceSessionSnapshot | null,
  errorCode: string | null,
  isOffline: boolean,
  localRecording: LocalVoiceRecordingState
): { label: string; toneClass: string; dotClass: string } {
  if (localRecording.isRecordingLocal) {
    const mins = Math.floor(localRecording.elapsedSeconds / 60);
    const secs = String(localRecording.elapsedSeconds % 60).padStart(2, "0");
    const label =
      localRecording.maxSeconds > 0
        ? `Mic Live (Local) · ${mins}:${secs}`
        : "Mic Live (Local)";
    return {
      label,
      toneClass: "border-red-500/80 bg-red-950/80 text-red-100",
      dotClass: "bg-red-400 animate-pulse",
    };
  }
  if (isOffline || status === "offline") {
    return {
      label: "Voice Offline",
      toneClass: "border-amber-700/70 bg-amber-950/60 text-amber-200",
      dotClass: "bg-amber-400",
    };
  }
  if (errorCode === "VOICE_DISABLED") {
    return {
      label: "Voice Disabled",
      toneClass: "border-slate-700 bg-slate-900 text-slate-400",
      dotClass: "bg-slate-500",
    };
  }
  if (!data || !data.state) {
    return {
      label: "Mic Off",
      toneClass: "border-slate-700 bg-slate-900 text-slate-300",
      dotClass: "bg-slate-500",
    };
  }
  if (data.consent?.emergency_stop_active || data.state === "stopped") {
    return {
      label: "Voice Stopped",
      toneClass: "border-rose-700/70 bg-rose-950/60 text-rose-200",
      dotClass: "bg-rose-400",
    };
  }
  if (data.state === "error") {
    return {
      label: "Voice Error",
      toneClass: "border-rose-700/70 bg-rose-950/60 text-rose-200",
      dotClass: "bg-rose-400",
    };
  }
  if (data.state === "streaming" || data.state === "processing") {
    return {
      label: "Streaming Audio to Gemini",
      toneClass: "border-rose-500/80 bg-rose-950/80 text-rose-100",
      dotClass: "bg-rose-400 animate-pulse",
    };
  }
  if (data.state === "capturing") {
    return {
      label: "Mic Live (Local)",
      toneClass: "border-red-500/80 bg-red-950/80 text-red-100",
      dotClass: "bg-red-400 animate-pulse",
    };
  }
  if (data.state === "armed" || data.consent?.local_microphone_capture) {
    return {
      label: "Mic Armed",
      toneClass: "border-amber-600/70 bg-amber-950/60 text-amber-200",
      dotClass: "bg-amber-400",
    };
  }
  return {
    label: "Mic Off",
    toneClass: "border-slate-700 bg-slate-900 text-slate-300",
    dotClass: "bg-slate-500",
  };
}

export function DashboardShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [stopOpen, setStopOpen] = useState(false);
  const [localRecording, setLocalRecording] = useState<LocalVoiceRecordingState>(
    () => getLocalVoiceRecordingState()
  );

  useEffect(() => {
    setLocalRecording(getLocalVoiceRecordingState());
    return subscribeLocalVoiceRecordingState(setLocalRecording);
  }, []);

  const fetchHealth = useCallback((signal: AbortSignal) => getHealth(signal), []);
  const fetchPending = useCallback(
    (signal: AbortSignal) => getPendingApprovals(signal),
    []
  );
  const fetchVoice = useCallback(
    (signal: AbortSignal) => getVoiceStatus(undefined, signal),
    []
  );

  const health = usePolling(fetchHealth, { intervalMs: 5000 });
  const pending = usePolling(fetchPending, { intervalMs: 5000 });
  const voice = usePolling(fetchVoice, { intervalMs: 5000 });

  const backendOnline = health.status === "success" && health.data?.status === "ok";
  const pendingCount = pending.data?.count ?? 0;
  const voiceBadge = resolveVoiceBadge(
    voice.status,
    voice.data,
    voice.error?.errorCode ?? null,
    voice.error?.isOffline ?? false,
    localRecording
  );

  const activeSessionId =
    pending.data?.items[0]?.session_id ??
    readActiveTaskRef()?.sessionId ??
    voice.data?.session_id ??
    "";

  return (
    <div className="min-h-screen bg-[#0b101b] text-slate-100">
      <header className="sticky top-0 z-20 border-b border-slate-800/90 bg-slate-950/90 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-4 py-3 sm:px-6">
          <div className="flex flex-wrap items-center gap-6">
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

            <nav aria-label="Primary navigation" className="flex flex-wrap items-center gap-1">
              {NAV_ITEMS.map((item) => {
                const active =
                  item.href === "/"
                    ? pathname === "/"
                    : pathname.startsWith(item.href);
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    className={`rounded-lg px-3 py-1.5 text-sm font-medium transition ${active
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

            <Link
              href="/voice"
              data-testid="voice-status-badge"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium hover:opacity-90 ${voiceBadge.toneClass}`}
            >
              <span className={`h-1.5 w-1.5 rounded-full ${voiceBadge.dotClass}`} />
              {voiceBadge.label}
            </Link>

            <Link
              href="/approvals"
              data-testid="pending-approvals-badge"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium ${pendingCount > 0
                ? "border-amber-600/70 bg-amber-950/60 text-amber-200 hover:bg-amber-900/60"
                : "border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800"
                }`}
            >
              Pending Approvals: {pendingCount}
            </Link>

            <button
              type="button"
              data-testid="global-emergency-stop-btn"
              onClick={() => {
                abortActiveLocalRecording();
                setStopOpen(true);
              }}
              className="inline-flex items-center rounded-full border border-rose-500/80 bg-rose-600/90 px-3 py-1 font-semibold text-white hover:bg-rose-500"
            >
              Emergency Stop
            </button>

            <Link
              href="/health"
              data-testid="backend-health-badge"
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium ${backendOnline
                ? "border-sky-700/60 bg-sky-950/60 text-sky-300"
                : health.status === "loading"
                  ? "border-slate-700 bg-slate-900 text-slate-400"
                  : "border-rose-700/70 bg-rose-950/60 text-rose-300"
                }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${backendOnline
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

      <EmergencyStopModal
        open={stopOpen}
        initialSessionId={activeSessionId}
        onClose={() => setStopOpen(false)}
        onStopped={() => {
          abortActiveLocalRecording();
          pending.refresh();
          health.refresh();
          voice.refresh();
        }}
      />
    </div>
  );
}
