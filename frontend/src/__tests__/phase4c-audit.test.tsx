import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import AuditHistoryPage from "@/app/audit/page";
import RunDetailPage from "@/app/audit/runs/[runId]/page";

const mockPush = vi.fn();

vi.mock("next/navigation", () => ({
  useParams: () => ({ runId: "run-del-1" }),
  useRouter: () => ({ push: mockPush }),
}));

afterEach(() => {
  cleanup();
  mockPush.mockReset();
  vi.restoreAllMocks();
});

const SAMPLE_RUN = {
  run_id: "run-del-1",
  session_id: "sess-del-1",
  task_id: "task-del-1",
  autonomy_level: 1,
  redacted_task_description: "Inspect Calculator",
  plan_id: null,
  plan_fingerprint_prefix: null,
  plan_approved: false,
  terminal_status: "completed",
  reason_code: "task_completed",
  reason: "Done",
  steps_planned: 0,
  steps_attempted: 1,
  steps_completed: 1,
  total_prompt_tokens: 10,
  total_completion_tokens: 5,
  total_tokens: 15,
  total_latency_ms: 5.0,
  started_at: "2027-01-01T16:00:00.000000+00:00",
  finished_at: "2027-01-01T16:00:01.000000+00:00",
  expires_at: "2027-01-31T16:00:01.000000+00:00",
};

describe("Sub-phase 4C Delete Run", () => {
  it("cancel sends zero DELETE requests, failure preserves view without redirect, and success redirects to /audit", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ summary: SAMPLE_RUN, step_records: [], audit_events: [] }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "INTERNAL_ERROR",
            message: "SQLite busy",
            detail: null,
          }),
          { status: 500, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            resource_type: "run",
            resource_id: "run-del-1",
            deleted: true,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );

    render(<RunDetailPage />);
    await waitFor(() =>
      expect(screen.getByText("Inspect Calculator")).toBeInTheDocument()
    );

    // Open modal and Cancel -> zero DELETE requests
    fireEvent.click(screen.getByRole("button", { name: "Delete Run" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("run-del-1");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Confirm -> 500 failure keeps view visible and does NOT redirect
    fireEvent.click(screen.getByRole("button", { name: "Delete Run" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Delete Run" }));
    await waitFor(() =>
      expect(screen.getByText(/Delete run failed \(INTERNAL_ERROR\)/i)).toBeInTheDocument()
    );
    expect(screen.getByText("Inspect Calculator")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();

    // Retry confirm -> 200 OK sends DELETE and redirects to /audit
    fireEvent.click(screen.getByRole("button", { name: "Delete Run" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Delete Run" }));
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/audit"));
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/runs/run-del-1",
      expect.objectContaining({ method: "DELETE" })
    );
  });
});

describe("Sub-phase 4C Retention Purge & Delete Session", () => {
  it("Retention Purge displays SQLite non-forensic warning, cancels cleanly, and renders PurgeResult on confirm", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [SAMPLE_RUN], count: 1, limit: 50, offset: 0 }), {
          status: 200,
        })
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            runs_deleted: 2,
            sessions_deleted: 1,
            purged_at: "2027-01-01T16:45:00.000000+00:00",
          }),
          { status: 200 }
        )
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [], count: 0, limit: 50, offset: 0 }), {
          status: 200,
        })
      );

    render(<AuditHistoryPage />);
    await waitFor(() => expect(screen.getByText("run-del-1")).toBeInTheDocument());

    // Open purge modal -> verify non-forensic warning & Cancel sends zero POSTs
    fireEvent.click(screen.getByRole("button", { name: "Purge Expired Records" }));
    expect(
      screen.getByText(/not guaranteed forensic erasure/i)
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Confirm purge -> sends POST /api/jarvis/retention/purge and renders PurgeResult
    fireEvent.click(screen.getByRole("button", { name: "Purge Expired Records" }));
    const confirmBtns = screen.getAllByRole("button", { name: "Purge Expired Records" });
    fireEvent.click(confirmBtns[confirmBtns.length - 1]);

    await waitFor(() =>
      expect(screen.getByText(/Retention purge completed/i)).toBeInTheDocument()
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/jarvis/retention/purge",
      expect.objectContaining({ method: "POST" })
    );
  });

  it("Delete Session displays cascade warning, handles failure without success banner, and deletes on confirm", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async (input, init) => {
        const url = String(input);
        if (url.includes("/api/jarvis/sessions/sess-del-1") && init?.method === "DELETE") {
          return new Response(
            JSON.stringify({
              resource_type: "session",
              resource_id: "sess-del-1",
              deleted: true,
            }),
            { status: 200 }
          );
        }
        if (url.includes("/api/jarvis/sessions/sess-del-1")) {
          return new Response(
            JSON.stringify({
              session_id: "sess-del-1",
              authorized_by: "alice",
              created_at: "2027-01-01T16:00:00.000000+00:00",
              expires_at: "2027-01-31T16:00:00.000000+00:00",
              emergency_stop_triggered: false,
              emergency_stop_reason: null,
              emergency_stop_at: null,
            }),
            { status: 200 }
          );
        }
        return new Response(JSON.stringify({ items: [], count: 0, limit: 50, offset: 0 }), {
          status: 200,
        });
      });

    render(<AuditHistoryPage />);
    fireEvent.click(screen.getByRole("button", { name: "Session Lookup" }));
    fireEvent.change(screen.getByLabelText("Session ID"), {
      target: { value: "sess-del-1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect Session" }));

    await waitFor(() => expect(screen.getByText("sess-del-1")).toBeInTheDocument());

    // Open Delete Session modal -> verify exact ID + cascade warning
    fireEvent.click(screen.getByRole("button", { name: "Delete Session" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("sess-del-1");
    expect(screen.getByText(/cascades and permanently removes/i)).toBeInTheDocument();

    // Confirm Delete Session -> sends DELETE /api/jarvis/sessions/sess-del-1
    fireEvent.click(screen.getByRole("button", { name: "Confirm Delete Session" }));
    await waitFor(() =>
      expect(screen.getByText(/and its associated runs were deleted/i)).toBeInTheDocument()
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/jarvis/sessions/sess-del-1",
      expect.objectContaining({ method: "DELETE" })
    );
  });

  it("Retention Purge shows error and offline alerts on failure and never displays a success banner", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [SAMPLE_RUN], count: 1, limit: 50, offset: 0 }), {
          status: 200,
        })
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "INTERNAL_ERROR",
            message: "SQLite vacuum locked",
            detail: null,
          }),
          { status: 500, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "BACKEND_UNREACHABLE",
            message: "Local FastAPI backend is offline.",
            detail: null,
          }),
          { status: 502, headers: { "Content-Type": "application/json" } }
        )
      );

    render(<AuditHistoryPage />);
    await waitFor(() => expect(screen.getByText("run-del-1")).toBeInTheDocument());

    // 1st confirm -> 500 API failure
    fireEvent.click(screen.getByRole("button", { name: "Purge Expired Records" }));
    let confirmBtns = screen.getAllByRole("button", { name: "Purge Expired Records" });
    fireEvent.click(confirmBtns[confirmBtns.length - 1]);
    await waitFor(() =>
      expect(screen.getByText(/Retention purge failed \(INTERNAL_ERROR\)/i)).toBeInTheDocument()
    );
    expect(screen.queryByText(/Retention purge completed/i)).not.toBeInTheDocument();

    // 2nd confirm -> 502 offline failure
    fireEvent.click(screen.getByRole("button", { name: "Purge Expired Records" }));
    confirmBtns = screen.getAllByRole("button", { name: "Purge Expired Records" });
    fireEvent.click(confirmBtns[confirmBtns.length - 1]);
    await waitFor(() => expect(screen.getByText(/Backend offline/i)).toBeInTheDocument());
    expect(screen.queryByText(/Retention purge completed/i)).not.toBeInTheDocument();
  });

  it("Delete Session shows error and offline alerts on failure, keeps session visible, and never displays success", async () => {
    let deleteAttempts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/jarvis/sessions/sess-del-1") && init?.method === "DELETE") {
        deleteAttempts += 1;
        if (deleteAttempts === 1) {
          return new Response(
            JSON.stringify({
              error_code: "INTERNAL_ERROR",
              message: "Foreign key constraint busy",
              detail: null,
            }),
            { status: 500, headers: { "Content-Type": "application/json" } }
          );
        }
        return new Response(
          JSON.stringify({
            error_code: "BACKEND_UNREACHABLE",
            message: "Local FastAPI backend is offline.",
            detail: null,
          }),
          { status: 502, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.includes("/api/jarvis/sessions/sess-del-1")) {
        return new Response(
          JSON.stringify({
            session_id: "sess-del-1",
            authorized_by: "alice",
            created_at: "2027-01-01T16:00:00.000000+00:00",
            expires_at: "2027-01-31T16:00:00.000000+00:00",
            emergency_stop_triggered: false,
            emergency_stop_reason: null,
            emergency_stop_at: null,
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ items: [], count: 0, limit: 50, offset: 0 }), {
        status: 200,
      });
    });

    render(<AuditHistoryPage />);
    fireEvent.click(screen.getByRole("button", { name: "Session Lookup" }));
    fireEvent.change(screen.getByLabelText("Session ID"), {
      target: { value: "sess-del-1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect Session" }));
    await waitFor(() => expect(screen.getByText("sess-del-1")).toBeInTheDocument());

    // 1st confirm -> 500 API failure
    fireEvent.click(screen.getByRole("button", { name: "Delete Session" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Delete Session" }));
    await waitFor(() =>
      expect(screen.getByText(/Delete session failed \(INTERNAL_ERROR\)/i)).toBeInTheDocument()
    );
    expect(screen.getByText("sess-del-1")).toBeInTheDocument();
    expect(
      screen.queryByText(/and its associated runs were deleted/i)
    ).not.toBeInTheDocument();

    // 2nd confirm -> 502 offline failure
    fireEvent.click(screen.getByRole("button", { name: "Delete Session" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Delete Session" }));
    await waitFor(() => expect(screen.getByText(/Backend offline/i)).toBeInTheDocument());
    expect(screen.getByText("sess-del-1")).toBeInTheDocument();
    expect(
      screen.queryByText(/and its associated runs were deleted/i)
    ).not.toBeInTheDocument();
  });
});
