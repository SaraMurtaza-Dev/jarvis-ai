import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApprovalCard } from "@/components/ApprovalCard";
import { ConfirmModal } from "@/components/ConfirmModal";
import { EmergencyStopModal } from "@/components/EmergencyStopModal";
import {
  deleteRun,
  deleteSession,
  getTaskStatus,
  purgeRetention,
  submitApprovalDecision,
  submitTask,
  triggerEmergencyStop,
} from "@/lib/api-client";
import {
  clearActiveTaskRef,
  readActiveTaskRef,
  writeActiveTaskRef,
} from "@/lib/session-ref";
import type { PendingApprovalView } from "@/lib/types";

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
});

function makePendingApproval(
  overrides: Partial<PendingApprovalView> = {}
): PendingApprovalView {
  return {
    approval_id: "appr-test-01",
    kind: "action",
    session_id: "sess-1",
    task_id: "task-1",
    step_number: 1,
    proposal_or_plan_id: "prop-1",
    fingerprint_prefix: "aabbccddeeff",
    target_app: "Calculator",
    window_id: "win-1",
    target_hash_prefix: "112233445566",
    risk_tier: "low",
    requires_explicit_yes: false,
    redacted_summary: "Step 1: noop on Calculator",
    created_at: "2027-01-01T16:00:00.000000+00:00",
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    ...overrides,
  };
}

describe("Sub-phase 4A API client methods and session-ref helper", () => {
  it("dispatches all 7 new endpoints with exact methods and URLs", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    await submitTask({
      task_id: "task-1",
      task_description: "Inspect Calculator",
      authorized_by: "alice",
      authorized_app: "Calculator",
      authorized_bundle_id: "com.apple.calculator",
      allowed_apps: ["Calculator"],
      allowed_actions: ["noop"],
      explicit_human_authorization: true,
    });
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/tasks",
      expect.objectContaining({ method: "POST" })
    );

    await getTaskStatus("task-1");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/tasks/task-1",
      expect.objectContaining({ method: "GET" })
    );

    await submitApprovalDecision("appr-1", {
      decision: "approve",
      fingerprint_prefix: "aabbccddeeff",
      target_hash_prefix: "112233445566",
    });
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/approvals/appr-1",
      expect.objectContaining({ method: "POST" })
    );

    await triggerEmergencyStop("sess-1", { reason: "Stop now" });
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/sessions/sess-1/emergency-stop",
      expect.objectContaining({ method: "POST" })
    );

    await deleteRun("run-1");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/runs/run-1",
      expect.objectContaining({ method: "DELETE" })
    );

    await deleteSession("sess-1");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/sessions/sess-1",
      expect.objectContaining({ method: "DELETE" })
    );

    await purgeRetention();
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/retention/purge",
      expect.objectContaining({ method: "POST" })
    );
  });

  it("reads, writes, clears, and sanitizes sessionStorage active task references", () => {
    expect(readActiveTaskRef()).toBeNull();
    writeActiveTaskRef({ taskId: "task-9", sessionId: "sess-9" });
    expect(readActiveTaskRef()).toEqual({ taskId: "task-9", sessionId: "sess-9" });
    clearActiveTaskRef();
    expect(readActiveTaskRef()).toBeNull();

    window.sessionStorage.setItem("jarvis.activeTaskRef", "{invalid-json");
    expect(readActiveTaskRef()).toBeNull();
  });
});

describe("Sub-phase 4A ConfirmModal and EmergencyStopModal", () => {
  it("ConfirmModal fires confirm/cancel callbacks and respects open=false", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    const { rerender } = render(
      <ConfirmModal
        open={false}
        title="Delete Run"
        description="Confirm deletion of run-1."
        onConfirm={onConfirm}
        onCancel={onCancel}
      />
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    rerender(
      <ConfirmModal
        open={true}
        title="Delete Run"
        description="Confirm deletion of run-1."
        confirmLabel="Delete Run"
        onConfirm={onConfirm}
        onCancel={onCancel}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete Run" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("EmergencyStopModal displays split two-part banner on live latch + persistence_failed and retry on 404", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "NOT_FOUND",
            message: "Session not found.",
            detail: null,
          }),
          { status: 404, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            session_id: "sess-live-1",
            emergency_stop_triggered: true,
            reason: "Operator stop",
            triggered_at: "2027-01-01T16:30:00.000000+00:00",
            persisted: false,
            persistence_failed: true,
            persistence_error: "StorageError: disk full",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );

    const onStopped = vi.fn();
    render(
      <EmergencyStopModal
        open={true}
        initialSessionId="sess-live-1"
        onClose={vi.fn()}
        onStopped={onStopped}
      />
    );

    // 1st attempt fails with 404 -> retry button remains enabled
    fireEvent.click(screen.getByRole("button", { name: "Trigger Emergency Stop" }));
    await waitFor(() =>
      expect(screen.getByText(/Emergency stop failed \(NOT_FOUND\)/i)).toBeInTheDocument()
    );
    const retryBtn = screen.getByRole("button", { name: "Retry Emergency Stop" });
    expect(retryBtn).not.toBeDisabled();

    // 2nd attempt succeeds with persistence_failed=true -> shows BOTH latched banner and amber warning
    fireEvent.click(retryBtn);
    await waitFor(() =>
      expect(
        screen.getByText(/Live Emergency Stop LATCHED/i)
      ).toBeInTheDocument()
    );
    expect(
      screen.getByText(/Audit persistence failed — live emergency stop remains active/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/StorageError: disk full/i)).toBeInTheDocument();
    expect(onStopped).toHaveBeenCalledTimes(1);
  });
});

describe("Sub-phase 4A ApprovalCard", () => {
  it("enforces Level 2 literal yes confirmation, submits exact binding prefixes, and handles 409 conflict", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            approval_id: "appr-l2",
            status: "approved",
            decided_at: "2027-01-01T16:31:00.000000+00:00",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "APPROVAL_CONFLICT",
            message: "Approval already resolved.",
            detail: null,
          }),
          { status: 409, headers: { "Content-Type": "application/json" } }
        )
      );

    const onResolved = vi.fn();
    const l2Approval = makePendingApproval({
      approval_id: "appr-l2",
      kind: "plan",
      requires_explicit_yes: true,
    });
    const r1 = render(<ApprovalCard approval={l2Approval} onResolved={onResolved} />);

    const approveBtn = screen.getByRole("button", { name: "Approve" });
    expect(approveBtn).toBeDisabled();

    const yesInput = screen.getByPlaceholderText(/Type yes to enable Approve/i);
    fireEvent.change(yesInput, { target: { value: "y" } });
    expect(approveBtn).toBeDisabled();

    fireEvent.change(yesInput, { target: { value: "yes" } });
    expect(approveBtn).not.toBeDisabled();

    fireEvent.click(approveBtn);
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/jarvis/approvals/appr-l2",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          decision: "approve",
          fingerprint_prefix: "aabbccddeeff",
          target_hash_prefix: "112233445566",
          confirm_text: "yes",
          reason: "",
        }),
      })
    );
    r1.unmount();

    // 409 conflict invokes onConflict and shows alert
    const onConflict = vi.fn();
    const l1Approval = makePendingApproval({ approval_id: "appr-conflict" });
    const r2 = render(<ApprovalCard approval={l1Approval} onConflict={onConflict} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(onConflict).toHaveBeenCalledTimes(1));
    expect(screen.getByText(/APPROVAL_CONFLICT/i)).toBeInTheDocument();
    r2.unmount();

    // Expired approval disables both Approve and Deny
    const expired = makePendingApproval({
      approval_id: "appr-exp",
      expires_at: "2020-01-01T00:00:00.000000+00:00",
    });
    render(<ApprovalCard approval={expired} />);
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Deny" })).toBeDisabled();
  });
});
