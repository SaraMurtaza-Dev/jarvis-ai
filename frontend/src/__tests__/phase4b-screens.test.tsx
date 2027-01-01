import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import ApprovalsQueuePage from "@/app/approvals/page";
import OverviewPage from "@/app/page";
import TaskMonitorPage from "@/app/tasks/[taskId]/page";
import NewTaskPage from "@/app/tasks/new/page";
import { DashboardShell } from "@/components/DashboardShell";
import { readActiveTaskRef, writeActiveTaskRef } from "@/lib/session-ref";

const mockPush = vi.fn();

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useParams: () => ({ taskId: "task-mon-1" }),
  useRouter: () => ({ push: mockPush }),
}));

afterEach(() => {
  cleanup();
  mockPush.mockReset();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
});

describe("Sub-phase 4B Task Submission Page", () => {
  it("never offers click/type_text, preserves values on 409 conflict, and stores ref + navigates on 202", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "ACTIVE_TASK_CONFLICT",
            message: "Another task is active.",
            detail: null,
          }),
          { status: 409, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            task_id: "task-sub-1",
            session_id: "sess-sub-1",
            autonomy_level: 1,
            state: "queued",
            pending_approval: null,
            task_result: null,
            plan_result: null,
            persisted_run_id: null,
            persistence_failed: false,
            persistence_error: null,
            created_at: "2027-01-01T16:40:00.000000+00:00",
            updated_at: "2027-01-01T16:40:00.000000+00:00",
          }),
          { status: 202, headers: { "Content-Type": "application/json" } }
        )
      );

    render(<NewTaskPage />);

    // Forbidden input actions must never be offered
    expect(screen.queryByLabelText(/^click/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/^type_text/i)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Task ID/i), {
      target: { value: "task-sub-1" },
    });
    fireEvent.change(screen.getByLabelText(/Task Description/i), {
      target: { value: "Verify Calculator safely" },
    });

    // Requires explicit human authorization checkbox
    fireEvent.click(screen.getByRole("button", { name: "Submit Task" }));
    expect(
      screen.getByText(/Explicit human authorization must be confirmed/i)
    ).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText(/explicitly authorize JARVIS/i));

    // 1st submit -> 409 ACTIVE_TASK_CONFLICT preserves form values
    fireEvent.click(screen.getByRole("button", { name: "Submit Task" }));
    await waitFor(() =>
      expect(screen.getByText(/ACTIVE_TASK_CONFLICT/i)).toBeInTheDocument()
    );
    expect(screen.getByLabelText(/Task Description/i)).toHaveValue(
      "Verify Calculator safely"
    );

    // 2nd submit -> 202 Accepted writes sessionStorage and navigates to /tasks/task-sub-1
    fireEvent.click(screen.getByRole("button", { name: "Submit Task" }));
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/tasks/task-sub-1"));
    expect(readActiveTaskRef()).toEqual({
      taskId: "task-sub-1",
      sessionId: "sess-sub-1",
    });
  });

  it("enforces Level 2 explicit opt-in and max_plan_steps bounds before submitting", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          task_id: "task-l2-1",
          session_id: "sess-l2-1",
          autonomy_level: 2,
          state: "queued",
          pending_approval: null,
          task_result: null,
          plan_result: null,
          persisted_run_id: null,
          persistence_failed: false,
          persistence_error: null,
          created_at: "2027-01-01T16:40:00.000000+00:00",
          updated_at: "2027-01-01T16:40:00.000000+00:00",
        }),
        { status: 202, headers: { "Content-Type": "application/json" } }
      )
    );

    render(<NewTaskPage />);

    fireEvent.change(screen.getByLabelText(/Task ID/i), {
      target: { value: "task-l2-1" },
    });
    fireEvent.change(screen.getByLabelText(/Task Description/i), {
      target: { value: "Run bounded Level 2 verification plan" },
    });
    fireEvent.click(screen.getByLabelText(/explicitly authorize JARVIS/i));

    // Switch to Level 2 without checking explicit Level 2 opt-in
    fireEvent.click(
      screen.getByLabelText(/Level 2 — Bounded multi-step plan/i)
    );
    fireEvent.click(screen.getByRole("button", { name: "Submit Task" }));
    expect(
      screen.getByText(/Level 2 bounded planning requires explicit Level 2 opt-in/i)
    ).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();

    // Check explicit Level 2 opt-in but enter out-of-range max_plan_steps (101)
    fireEvent.click(
      screen.getByLabelText(/explicitly opt in to Level 2 bounded multi-step planning/i)
    );
    fireEvent.change(screen.getByLabelText(/Max Plan Steps/i), {
      target: { value: "101" },
    });
    const form = screen.getByRole("button", { name: "Submit Task" }).closest("form");
    expect(form).not.toBeNull();
    fireEvent.submit(form!);
    expect(
      screen.getByText(/max_plan_steps must be an integer between 1 and 100/i)
    ).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();

    // Valid max_plan_steps -> submits Level 2 payload and navigates
    fireEvent.change(screen.getByLabelText(/Max Plan Steps/i), {
      target: { value: "5" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Submit Task" }));
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/tasks/task-l2-1"));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body).toMatchObject({
      task_id: "task-l2-1",
      autonomy_level: 2,
      explicit_level2_opt_in: true,
      max_plan_steps: 5,
    });
  });
});

describe("Sub-phase 4B Task Monitor & Approval Queue", () => {
  it("renders terminal result preserved on persistence_failed and clears sessionStorage", async () => {
    writeActiveTaskRef({ taskId: "task-mon-1", sessionId: "sess-mon-1" });

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          task_id: "task-mon-1",
          session_id: "sess-mon-1",
          autonomy_level: 1,
          state: "completed",
          pending_approval: null,
          task_result: {
            session_id: "sess-mon-1",
            task_id: "task-mon-1",
            redacted_task_description: "Checked Calculator",
            terminal_status: "completed",
            reason_code: "task_completed",
            reason: "Completed cleanly",
            steps_attempted: 1,
            steps_completed: 1,
            step_records: [],
            audit_events: [],
            total_latency_ms: 9.5,
            total_prompt_tokens: 20,
            total_completion_tokens: 10,
            total_tokens: 30,
            started_at: "2027-01-01T16:40:00.000000+00:00",
            finished_at: "2027-01-01T16:40:01.000000+00:00",
          },
          plan_result: null,
          persisted_run_id: null,
          persistence_failed: true,
          persistence_error: "SQLite disk full",
          created_at: "2027-01-01T16:40:00.000000+00:00",
          updated_at: "2027-01-01T16:40:01.000000+00:00",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      )
    );

    render(<TaskMonitorPage />);
    await waitFor(() =>
      expect(
        screen.getByText(/Audit persistence failed — terminal execution result preserved below/i)
      ).toBeInTheDocument()
    );
    expect(screen.getByText("Checked Calculator")).toBeInTheDocument();
    expect(screen.getByText("SQLite disk full")).toBeInTheDocument();
    expect(readActiveTaskRef()).toBeNull();
  });

  it("renders ApprovalQueuePage and submits approval decision", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            items: [
              {
                approval_id: "appr-q-1",
                kind: "action",
                session_id: "sess-q-1",
                task_id: "task-q-1",
                step_number: 1,
                proposal_or_plan_id: "prop-q-1",
                fingerprint_prefix: "aabbccddeeff",
                target_app: "Calculator",
                window_id: "win-1",
                target_hash_prefix: "112233445566",
                risk_tier: "low",
                requires_explicit_yes: false,
                redacted_summary: "Step 1: noop on Calculator",
                created_at: "2027-01-01T16:40:00.000000+00:00",
                expires_at: new Date(Date.now() + 60_000).toISOString(),
              },
            ],
            count: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            approval_id: "appr-q-1",
            status: "approved",
            decided_at: "2027-01-01T16:40:05.000000+00:00",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [], count: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      );

    render(<ApprovalsQueuePage />);
    await waitFor(() =>
      expect(screen.getByText("Step 1: noop on Calculator")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(screen.getByText("No pending approvals")).toBeInTheDocument()
    );
  });
});

describe("Sub-phase 4B DashboardShell Emergency Stop & Overview Refresh Recovery", () => {
  it("opens global EmergencyStopModal from DashboardShell and verifies active task on Overview", async () => {
    writeActiveTaskRef({ taskId: "task-rec-1", sessionId: "sess-rec-1" });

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
      if (url.includes("/api/jarvis/tasks/task-rec-1")) {
        return new Response(
          JSON.stringify({
            task_id: "task-rec-1",
            session_id: "sess-rec-1",
            autonomy_level: 1,
            state: "running",
            pending_approval: null,
            task_result: null,
            plan_result: null,
            persisted_run_id: null,
            persistence_failed: false,
            persistence_error: null,
            created_at: "2027-01-01T16:40:00.000000+00:00",
            updated_at: "2027-01-01T16:40:02.000000+00:00",
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ items: [], count: 0, limit: 5, offset: 0 }), {
        status: 200,
      });
    });

    render(
      <DashboardShell>
        <OverviewPage />
      </DashboardShell>
    );

    expect(screen.getByRole("link", { name: "Approvals" })).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId("recovered-active-task-card")).toBeInTheDocument()
    );
    expect(screen.getByText(/task-rec-1/i)).toBeInTheDocument();

    // Global Emergency Stop opens modal pre-filled with sess-rec-1
    fireEvent.click(screen.getByTestId("global-emergency-stop-btn"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByLabelText(/Session ID/i)).toHaveValue("sess-rec-1");
  });
});
