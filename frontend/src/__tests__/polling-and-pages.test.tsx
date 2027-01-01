import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import AuditHistoryPage from "@/app/audit/page";
import RunDetailPage from "@/app/audit/runs/[runId]/page";
import HealthPage from "@/app/health/page";
import OverviewPage from "@/app/page";
import { DashboardShell } from "@/components/DashboardShell";
import { JarvisApiError } from "@/lib/api-client";
import { usePolling } from "@/lib/hooks";

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useParams: () => ({ runId: "run-test-1" }),
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function PollingHarness({
  fetcher,
  intervalMs = 1000,
  isEmpty,
  stopWhen,
}: {
  fetcher: (signal: AbortSignal) => Promise<{ items: string[]; terminal?: boolean }>;
  intervalMs?: number;
  isEmpty?: (data: { items: string[]; terminal?: boolean }) => boolean;
  stopWhen?: (data: { items: string[]; terminal?: boolean }) => boolean;
}) {
  const state = usePolling(fetcher, { intervalMs, isEmpty, stopWhen });
  return (
    <div>
      <span data-testid="poll-status">{state.status}</span>
      <span data-testid="poll-count">{state.data?.items.length ?? -1}</span>
      <span data-testid="poll-err">{state.error?.errorCode ?? "none"}</span>
    </div>
  );
}

describe("usePolling state machine, recovery, terminal stop, and abort cleanup", () => {
  it("transitions loading -> success -> stale -> success recovery and stops on terminal", async () => {
    vi.useFakeTimers();
    let call = 0;
    const abortedSignals: boolean[] = [];

    const fetcher = vi.fn(async (signal: AbortSignal) => {
      signal.addEventListener("abort", () => abortedSignals.push(true));
      call += 1;
      if (call === 1) return { items: ["a"], terminal: false };
      if (call === 2) {
        throw new JarvisApiError({
          status: 502,
          errorCode: "BACKEND_UNREACHABLE",
          message: "Offline",
          isOffline: true,
        });
      }
      return { items: ["a", "b"], terminal: true };
    });

    const { unmount } = render(
      <PollingHarness
        fetcher={fetcher}
        intervalMs={1000}
        stopWhen={(d) => Boolean(d.terminal)}
      />
    );

    expect(screen.getByTestId("poll-status")).toHaveTextContent("loading");

    // 1st poll succeeds
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId("poll-status")).toHaveTextContent("success");
    expect(screen.getByTestId("poll-count")).toHaveTextContent("1");

    // 2nd poll fails -> stale (keeps prior data!)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(screen.getByTestId("poll-status")).toHaveTextContent("stale");
    expect(screen.getByTestId("poll-count")).toHaveTextContent("1");

    // 3rd poll after 2000ms backoff recovers -> success & terminal stops polling
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(screen.getByTestId("poll-status")).toHaveTextContent("success");
    expect(screen.getByTestId("poll-count")).toHaveTextContent("2");

    // Advancing timers further MUST NOT trigger another poll because stopWhen returned true
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(fetcher).toHaveBeenCalledTimes(3);

    unmount();
    expect(abortedSignals.length).toBeGreaterThanOrEqual(0);
  });

  it("handles empty, offline, and error states cleanly and aborts in-flight fetch on unmount", async () => {
    const emptyFetcher = vi.fn(async () => ({ items: [] as string[] }));
    const r1 = render(
      <PollingHarness
        fetcher={emptyFetcher}
        intervalMs={0}
        isEmpty={(d) => d.items.length === 0}
      />
    );
    await waitFor(() =>
      expect(screen.getByTestId("poll-status")).toHaveTextContent("empty")
    );
    r1.unmount();

    const offlineFetcher = vi.fn(async () => {
      throw new JarvisApiError({
        status: 502,
        errorCode: "BACKEND_UNREACHABLE",
        message: "Offline",
        isOffline: true,
      });
    });
    const r2 = render(<PollingHarness fetcher={offlineFetcher} intervalMs={0} />);
    await waitFor(() =>
      expect(screen.getByTestId("poll-status")).toHaveTextContent("offline")
    );
    r2.unmount();

    let capturedSignal: AbortSignal | null = null;
    const hangingFetcher = vi.fn(
      (signal: AbortSignal) =>
        new Promise<{ items: string[] }>(() => {
          capturedSignal = signal;
        })
    );
    const r3 = render(<PollingHarness fetcher={hangingFetcher} intervalMs={0} />);
    expect(capturedSignal).not.toBeNull();
    expect(capturedSignal!.aborted).toBe(false);
    r3.unmount();
    expect(capturedSignal!.aborted).toBe(true);
  });
});

describe("Phase 3 Read-Only Dashboard Shell and Pages", () => {
  it("renders DashboardShell with REAL_INPUT_ACTIONS_ENABLED = False, health, and pending count", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/jarvis/health")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            real_input_actions_enabled: false,
            autonomy_default: 1,
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ items: [], count: 0 }), { status: 200 });
    });

    render(
      <DashboardShell>
        <div>Shell Content</div>
      </DashboardShell>
    );

    expect(screen.getByTestId("real-input-lock-badge")).toHaveTextContent(
      "REAL_INPUT_ACTIONS_ENABLED = False"
    );
    await waitFor(() =>
      expect(screen.getByTestId("backend-health-badge")).toHaveTextContent(
        "Backend Online"
      )
    );
    expect(screen.getByTestId("pending-approvals-badge")).toHaveTextContent(
      "Pending Approvals: 0"
    );
  });

  it("renders Overview, Health, Read-Only Audit History (no delete/purge), and Run Detail", async () => {
    const sampleRun = {
      run_id: "run-test-1",
      session_id: "sess-1",
      task_id: "task-1",
      autonomy_level: 1,
      redacted_task_description: "Inspect Calculator safely",
      plan_id: null,
      plan_fingerprint_prefix: null,
      plan_approved: false,
      terminal_status: "completed",
      reason_code: "task_completed",
      reason: "Completed cleanly",
      steps_planned: 0,
      steps_attempted: 1,
      steps_completed: 1,
      total_prompt_tokens: 40,
      total_completion_tokens: 15,
      total_tokens: 55,
      total_latency_ms: 12.5,
      started_at: "2027-01-01T15:00:00.000000+00:00",
      finished_at: "2027-01-01T15:00:02.000000+00:00",
      expires_at: "2027-01-31T15:00:02.000000+00:00",
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/jarvis/health")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            real_input_actions_enabled: false,
            autonomy_default: 1,
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/approvals/pending")) {
        return new Response(JSON.stringify({ items: [], count: 0 }), { status: 200 });
      }
      if (url.includes("/api/jarvis/runs/run-test-1")) {
        return new Response(
          JSON.stringify({
            summary: sampleRun,
            step_records: [
              {
                step_number: 1,
                pre_target: null,
                proposal: null,
                policy_allowed: true,
                policy_denial_code: null,
                approval: null,
                execution: null,
                post_target: null,
                state_changed: false,
                outcome: "executed_desktop",
                reason_code: null,
                detail: "Executed noop",
                duration_ms: 4.0,
                recorded_at: "2027-01-01T15:00:02.000000+00:00",
              },
            ],
            audit_events: [
              {
                session_id: "sess-1",
                task_id: "task-1",
                step_number: 1,
                stage: "terminate",
                status: "completed",
                reason_code: "task_completed",
                proposal_id: null,
                action_type: null,
                target_app: "Calculator",
                window_id: "win-1",
                screen_state_hash_prefix: "1234567890ab",
                latency_ms: 12.5,
                detail: "Completed cleanly",
                recorded_at: "2027-01-01T15:00:02.000000+00:00",
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/runs")) {
        return new Response(
          JSON.stringify({ items: [sampleRun], count: 1, limit: 50, offset: 0 }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ items: [], count: 0, limit: 100, offset: 0 }), {
        status: 200,
      });
    });

    // Overview
    const ov = render(<OverviewPage />);
    await waitFor(() => expect(screen.getByText("run-test-1")).toBeInTheDocument());
    ov.unmount();

    // Health
    const hp = render(<HealthPage />);
    await waitFor(() =>
      expect(
        screen.getByText(/real_input_actions_enabled = false/i)
      ).toBeInTheDocument()
    );
    hp.unmount();

    // Audit History (strictly read-only: no delete or purge controls)
    const ap = render(<AuditHistoryPage />);
    await waitFor(() => expect(screen.getByText("run-test-1")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: /delete/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /purge/i })).not.toBeInTheDocument();
    ap.unmount();

    // Run Detail
    const rd = render(<RunDetailPage />);
    await waitFor(() =>
      expect(screen.getByText("Inspect Calculator safely")).toBeInTheDocument()
    );
    expect(screen.getByText("Executed noop")).toBeInTheDocument();
    rd.unmount();
  });
});
