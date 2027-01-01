import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import NewTaskPage from "@/app/tasks/new/page";
import VoiceDashboardPage from "@/app/voice/page";
import { DashboardShell } from "@/components/DashboardShell";
import type { VoiceSessionSnapshot } from "@/lib/types";
import { consumeVoiceDraftRef, writeVoiceDraftRef } from "@/lib/voice-draft-ref";

const mockPush = vi.fn();

vi.mock("next/navigation", () => ({
  usePathname: () => "/voice",
  useRouter: () => ({ push: mockPush }),
}));

afterEach(() => {
  cleanup();
  mockPush.mockReset();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
});

function makeVoiceSnapshot(
  overrides: Partial<VoiceSessionSnapshot> = {}
): VoiceSessionSnapshot {
  return {
    session_id: "sess-ui-voice-1",
    task_id: "task-voice-1",
    state: "idle",
    consent: {
      session_id: "sess-ui-voice-1",
      task_id: "task-voice-1",
      local_microphone_capture: false,
      send_audio_to_gemini: false,
      emergency_stop_active: false,
      updated_at: "2027-01-01T18:00:00.000000+00:00",
    },
    active_turn_id: null,
    provider_name: "mock-voice-api",
    real_input_actions_enabled: false,
    voice_approvals_enabled: false,
    recent_turns: [],
    updated_at: "2027-01-01T18:00:00.000000+00:00",
    ...overrides,
  };
}

describe("M11 Sub-phase 4B DashboardShell Voice Status Indicators", () => {
  it("renders Mic Armed, Mic Live (Local), Streaming Audio to Gemini, Voice Stopped, Voice Disabled, and Voice Offline states", async () => {
    const cases: {
      response: () => Response;
      expectedLabel: string;
    }[] = [
      {
        response: () =>
          new Response(
            JSON.stringify(
              makeVoiceSnapshot({
                state: "armed",
                consent: {
                  session_id: "sess-ui-voice-1",
                  task_id: "task-voice-1",
                  local_microphone_capture: true,
                  send_audio_to_gemini: false,
                  emergency_stop_active: false,
                  updated_at: "2027-01-01T18:00:00.000000+00:00",
                },
              })
            ),
            { status: 200 }
          ),
        expectedLabel: "Mic Armed",
      },
      {
        response: () =>
          new Response(
            JSON.stringify(makeVoiceSnapshot({ state: "capturing" })),
            { status: 200 }
          ),
        expectedLabel: "Mic Live (Local)",
      },
      {
        response: () =>
          new Response(
            JSON.stringify(makeVoiceSnapshot({ state: "streaming" })),
            { status: 200 }
          ),
        expectedLabel: "Streaming Audio to Gemini",
      },
      {
        response: () =>
          new Response(
            JSON.stringify(
              makeVoiceSnapshot({
                state: "stopped",
                consent: {
                  session_id: "sess-ui-voice-1",
                  task_id: "task-voice-1",
                  local_microphone_capture: false,
                  send_audio_to_gemini: false,
                  emergency_stop_active: true,
                  updated_at: "2027-01-01T18:00:00.000000+00:00",
                },
              })
            ),
            { status: 200 }
          ),
        expectedLabel: "Voice Stopped",
      },
      {
        response: () =>
          new Response(
            JSON.stringify({
              error_code: "VOICE_DISABLED",
              message: "Voice disabled",
              detail: null,
            }),
            { status: 503 }
          ),
        expectedLabel: "Voice Disabled",
      },
      {
        response: () =>
          new Response(
            JSON.stringify({
              error_code: "BACKEND_UNREACHABLE",
              message: "Backend offline",
              detail: null,
            }),
            { status: 502 }
          ),
        expectedLabel: "Voice Offline",
      },
    ];

    for (const c of cases) {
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
        if (url.includes("/api/jarvis/voice/status")) {
          return c.response();
        }
        return new Response(JSON.stringify({}), { status: 200 });
      });

      render(
        <DashboardShell>
          <div>child</div>
        </DashboardShell>
      );

      await waitFor(() =>
        expect(screen.getByTestId("voice-status-badge")).toHaveTextContent(
          c.expectedLabel
        )
      );
      expect(screen.getByRole("link", { name: "Voice" })).toBeInTheDocument();
      cleanup();
      vi.restoreAllMocks();
    }
  });
});

describe("M11 Sub-phase 4B Voice Dashboard & Non-Authoritative Draft Handoff", () => {
  it("enforces separated consent toggles, submits mocked PTT turn, and hands off draft to /tasks/new", async () => {
    let localMic = false;
    let cloudAudio = false;

    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: localMic ? "armed" : "idle",
              consent: {
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                local_microphone_capture: localMic,
                send_audio_to_gemini: cloudAudio,
                emergency_stop_active: false,
                updated_at: "2027-01-01T18:00:00.000000+00:00",
              },
            })
          ),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/voice/consent") && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        if (body.scope === "local_microphone_capture") localMic = body.granted;
        if (body.scope === "send_audio_to_gemini") cloudAudio = body.granted;
        return new Response(
          JSON.stringify({
            session_id: "sess-ui-voice-1",
            task_id: "task-voice-1",
            local_microphone_capture: localMic,
            send_audio_to_gemini: cloudAudio,
            emergency_stop_active: false,
            updated_at: "2027-01-01T18:00:01.000000+00:00",
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/voice/turns") && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            metadata: {
              turn_id: "turn-ui-1",
              session_id: "sess-ui-voice-1",
              task_id: "task-voice-1",
              status: "completed",
              reason_code: "turn_completed",
              provider_name: "mock-voice-api",
              model_name: "mock-live-v1",
              audio_bytes_sent: 3200,
              audio_bytes_received: 0,
              duration_ms: 100.0,
              latency_ms: 2.5,
              draft_created: true,
              error_message: null,
              started_at: "2027-01-01T18:00:02.000000+00:00",
              finished_at: "2027-01-01T18:00:02.003000+00:00",
            },
            redacted_user_transcript: "Verify Calculator display safely",
            redacted_assistant_reply: "Prepared draft for review.",
            task_draft: {
              draft_id: "draft-ui-1",
              session_id: "sess-ui-voice-1",
              task_id: "task-voice-1",
              redacted_task_description: "Verify Calculator display safely",
              suggested_app: "Calculator",
              requires_human_review: true,
              created_at: "2027-01-01T18:00:02.003000+00:00",
            },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByText("sess-ui-voice-1")).toBeInTheDocument()
    );

    // PTT disabled until BOTH separated consents are granted
    const pttBtn = screen.getByTestId("submit-mock-voice-turn-btn");
    expect(pttBtn).toBeDisabled();

    fireEvent.click(screen.getByTestId("toggle-local-mic-consent"));
    await waitFor(() =>
      expect(screen.getByTestId("toggle-local-mic-consent")).toHaveTextContent(
        "Revoke Local Mic"
      )
    );
    expect(pttBtn).toBeDisabled();

    fireEvent.click(screen.getByTestId("toggle-send-audio-consent"));
    await waitFor(() => expect(pttBtn).not.toBeDisabled());

    // Submit mocked PTT turn -> renders draft card and navigates on Review click
    fireEvent.click(pttBtn);
    await waitFor(() =>
      expect(screen.getByTestId("voice-task-draft-card")).toBeInTheDocument()
    );
    expect(
      screen.getByText(/Draft Only — Requires Human Review/i)
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("review-draft-in-task-form-btn"));
    expect(mockPush).toHaveBeenCalledWith("/tasks/new");

    // Verify handoff stored in sessionStorage without auto-submitting
    const stored = consumeVoiceDraftRef();
    expect(stored).toEqual({
      draftId: "draft-ui-1",
      redactedTaskDescription: "Verify Calculator display safely",
      suggestedApp: "Calculator",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/jarvis/voice/turns",
      expect.objectContaining({ method: "POST" })
    );
  });

  it("prefills /tasks/new from VoiceTaskDraft once across remounts without checking authorization or auto-submitting", () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    writeVoiceDraftRef({
      draft_id: "draft-prefill-1",
      session_id: "sess-ui-voice-1",
      task_id: "task-voice-1",
      redacted_task_description: "Check Notes window safely",
      suggested_app: "Notes",
      requires_human_review: true,
      created_at: "2027-01-01T18:00:00.000000+00:00",
    });

    const first = render(<NewTaskPage />);
    expect(screen.getByTestId("voice-draft-loaded-banner")).toHaveTextContent(
      "draft-prefill-1"
    );
    expect(screen.getByLabelText(/Task Description/i)).toHaveValue(
      "Check Notes window safely"
    );
    expect(screen.getByLabelText(/^Authorized App \*/i)).toHaveValue("Notes");
    expect(
      screen.getByLabelText(/explicitly authorize JARVIS/i)
    ).not.toBeChecked();
    expect(fetchMock).not.toHaveBeenCalled();

    // Unmount and remount -> one-shot draft must NOT be re-populated
    first.unmount();
    render(<NewTaskPage />);
    expect(screen.queryByTestId("voice-draft-loaded-banner")).not.toBeInTheDocument();
    expect(screen.getByLabelText(/Task Description/i)).toHaveValue("");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("latches Emergency Stop across stale polls, invalidates displayed drafts, and blocks Stop/Reset bypass", async () => {
    let returnStaleNormalPoll = false;
    let turnCount = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: returnStaleNormalPoll ? "armed" : "armed",
              consent: {
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                local_microphone_capture: true,
                send_audio_to_gemini: true,
                emergency_stop_active: false,
                updated_at: "2027-01-01T18:00:00.000000+00:00",
              },
            })
          ),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/voice/turns") && init?.method === "POST") {
        turnCount += 1;
        if (turnCount === 1) {
          return new Response(
            JSON.stringify({
              metadata: {
                turn_id: "turn-draft-1",
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                status: "completed",
                reason_code: "turn_completed",
                provider_name: "mock-voice-api",
                model_name: "mock-live-v1",
                audio_bytes_sent: 3200,
                audio_bytes_received: 0,
                duration_ms: 100.0,
                latency_ms: 2.0,
                draft_created: true,
                error_message: null,
                started_at: "2027-01-01T18:00:00.000000+00:00",
                finished_at: "2027-01-01T18:00:01.000000+00:00",
              },
              redacted_user_transcript: "Draft before stop",
              redacted_assistant_reply: "Ready",
              task_draft: {
                draft_id: "draft-before-stop",
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                redacted_task_description: "Draft before stop",
                suggested_app: "Calculator",
                requires_human_review: true,
                created_at: "2027-01-01T18:00:01.000000+00:00",
              },
            }),
            { status: 200 }
          );
        }
        returnStaleNormalPoll = true;
        return new Response(
          JSON.stringify({
            error_code: "EMERGENCY_STOP_ACTIVE",
            message: "Emergency stop is active.",
            detail: null,
          }),
          { status: 409 }
        );
      }
      if (url.includes("/api/jarvis/voice/stop") && init?.method === "POST") {
        return new Response(JSON.stringify(makeVoiceSnapshot({ state: "stopped" })), {
          status: 200,
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByTestId("submit-mock-voice-turn-btn")).not.toBeDisabled()
    );

    // 1st turn produces a visible draft
    fireEvent.click(screen.getByTestId("submit-mock-voice-turn-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-task-draft-card")).toBeInTheDocument()
    );

    // 2nd turn hits 409 EMERGENCY_STOP_ACTIVE -> latches stop & clears displayed draft
    // even though the refreshed poll returns a stale emergency_stop_active=false payload
    fireEvent.click(screen.getByTestId("submit-mock-voice-turn-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-emergency-stop-banner")).toBeInTheDocument()
    );
    expect(screen.queryByTestId("voice-task-draft-card")).not.toBeInTheDocument();
    expect(screen.getByTestId("submit-mock-voice-turn-btn")).toBeDisabled();
    expect(screen.getByTestId("reset-voice-session-btn")).toBeDisabled();
    expect(screen.getByTestId("toggle-local-mic-consent")).toBeDisabled();

    // Clicking Stop (which clears actionError) MUST NOT unlatch emergencyStopped
    fireEvent.click(screen.getByTestId("stop-voice-session-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-emergency-stop-banner")).toBeInTheDocument()
    );
    expect(screen.getByTestId("submit-mock-voice-turn-btn")).toBeDisabled();
    expect(screen.getByTestId("reset-voice-session-btn")).toBeDisabled();
  });

  it("prevents turn submission in error, capturing, streaming, processing, and stopped states", async () => {
    const blockedStates: VoiceSessionSnapshot["state"][] = [
      "error",
      "capturing",
      "streaming",
      "processing",
      "stopped",
    ];
    for (const st of blockedStates) {
      vi.spyOn(globalThis, "fetch").mockResolvedValue(
        new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: st,
              consent: {
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                local_microphone_capture: true,
                send_audio_to_gemini: true,
                emergency_stop_active: false,
                updated_at: "2027-01-01T18:00:00.000000+00:00",
              },
            })
          ),
          { status: 200 }
        )
      );

      render(<VoiceDashboardPage />);
      await waitFor(() =>
        expect(screen.getByText("sess-ui-voice-1")).toBeInTheDocument()
      );
      expect(screen.getByTestId("submit-mock-voice-turn-btn")).toBeDisabled();
      cleanup();
      vi.restoreAllMocks();
    }
  });

  it("supports Stop -> Reset flow and handles 504 VOICE_TIMEOUT and 502 offline cleanly", async () => {
    let state: VoiceSessionSnapshot["state"] = "armed";
    let offlineMode = false;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (offlineMode) {
        return new Response(
          JSON.stringify({
            error_code: "BACKEND_UNREACHABLE",
            message: "Local FastAPI backend is offline.",
            detail: null,
          }),
          { status: 502 }
        );
      }
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state,
              consent: {
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                local_microphone_capture: state === "armed",
                send_audio_to_gemini: state === "armed",
                emergency_stop_active: false,
                updated_at: "2027-01-01T18:00:00.000000+00:00",
              },
            })
          ),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/voice/turns") && init?.method === "POST") {
        state = "error";
        return new Response(
          JSON.stringify({
            error_code: "VOICE_TIMEOUT",
            message: "Voice turn timed out.",
            detail: null,
          }),
          { status: 504 }
        );
      }
      if (url.includes("/api/jarvis/voice/stop") && init?.method === "POST") {
        state = "stopped";
        return new Response(JSON.stringify(makeVoiceSnapshot({ state: "stopped" })), {
          status: 200,
        });
      }
      if (url.includes("/api/jarvis/voice/reset") && init?.method === "POST") {
        state = "idle";
        return new Response(JSON.stringify(makeVoiceSnapshot({ state: "idle" })), {
          status: 200,
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByTestId("submit-mock-voice-turn-btn")).not.toBeDisabled()
    );

    // 504 VOICE_TIMEOUT -> displays error alert, disables PTT (state=error), enables Reset
    fireEvent.click(screen.getByTestId("submit-mock-voice-turn-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-action-error")).toHaveTextContent(
        "VOICE_TIMEOUT"
      )
    );
    await waitFor(() =>
      expect(screen.getByTestId("reset-voice-session-btn")).not.toBeDisabled()
    );
    expect(screen.getByTestId("submit-mock-voice-turn-btn")).toBeDisabled();

    // Stop -> Reset transitions cleanly to idle
    fireEvent.click(screen.getByTestId("stop-voice-session-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("reset-voice-session-btn")).not.toBeDisabled()
    );
    fireEvent.click(screen.getByTestId("reset-voice-session-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("reset-voice-session-btn")).toBeDisabled()
    );

    // Backend offline (502) disables consent & PTT controls cleanly
    offlineMode = true;
    fireEvent.click(screen.getByTestId("stop-voice-session-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-action-error")).toHaveTextContent(
        "Backend offline"
      )
    );
    expect(screen.getByTestId("submit-mock-voice-turn-btn")).toBeDisabled();
    expect(screen.getByTestId("toggle-local-mic-consent")).toBeDisabled();
    expect(screen.getByTestId("toggle-send-audio-consent")).toBeDisabled();
  });
});
