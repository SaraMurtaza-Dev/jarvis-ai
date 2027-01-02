import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import NewTaskPage from "@/app/tasks/new/page";
import VoiceDashboardPage from "@/app/voice/page";
import { DashboardShell } from "@/components/DashboardShell";
import * as audioCapture from "@/lib/audio-capture";
import type { VoiceSessionSnapshot } from "@/lib/types";
import { consumeVoiceDraftRef, writeVoiceDraftRef } from "@/lib/voice-draft-ref";
import { resetLocalVoiceRecordingState } from "@/lib/voice-recording-state";

const mockPush = vi.fn();

vi.mock("next/navigation", () => ({
  usePathname: () => "/voice",
  useRouter: () => ({ push: mockPush }),
}));

afterEach(() => {
  cleanup();
  mockPush.mockReset();
  window.sessionStorage.clear();
  resetLocalVoiceRecordingState();
  delete process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED;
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

  it("keeps Mocked PTT as default and gates Browser Microphone PTT with Pending Confirmation (zero auto-upload)", async () => {
    process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED = "true";

    let capturedOnLimitReached: ((clip: audioCapture.CapturedAudioClip) => void) | undefined;
    const stopSpy = vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "stop");
    const abortSpy = vi.spyOn(
      audioCapture.BrowserAudioRecorder.prototype,
      "abortAndDispose"
    );
    const startSpy = vi
      .spyOn(audioCapture.BrowserAudioRecorder.prototype, "start")
      .mockImplementation(async function (this: audioCapture.BrowserAudioRecorder, opts) {
        capturedOnLimitReached = opts.onLimitReached;
        Object.defineProperty(this, "isRecording", {
          configurable: true,
          get: () => true,
        });
        opts.onTick?.(1);
      });

    stopSpy.mockImplementation((byLimit = false) => ({
      pcmBytes: new Uint8Array(3200).fill(1),
      sampleRateHz: 16000,
      channels: 1,
      sampleWidthBytes: 2,
      durationSeconds: 0.1,
      stoppedByLimit: Boolean(byLimit),
    }));

    const turnPosts: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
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
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: "armed",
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
        turnPosts.push(String(init.body));
        return new Response(
          JSON.stringify({
            metadata: {
              turn_id: "turn-browser-1",
              session_id: "sess-ui-voice-1",
              task_id: "task-voice-1",
              status: "completed",
              reason_code: "turn_completed",
              provider_name: "gemini-live",
              model_name: "gemini-2.5-flash-native-audio-preview-12-2025",
              audio_bytes_sent: 3200,
              audio_bytes_received: 0,
              duration_ms: 100.0,
              latency_ms: 2.0,
              draft_created: true,
              error_message: null,
              started_at: "2027-01-01T18:00:00.000000+00:00",
              finished_at: "2027-01-01T18:00:01.000000+00:00",
            },
            redacted_user_transcript: "Verify Notes safely",
            redacted_assistant_reply: "Draft ready.",
            task_draft: {
              draft_id: "draft-browser-1",
              session_id: "sess-ui-voice-1",
              task_id: "task-voice-1",
              redacted_task_description: "Verify Notes safely",
              suggested_app: "Notes",
              requires_human_review: true,
              created_at: "2027-01-01T18:00:01.000000+00:00",
            },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const view = render(
      <DashboardShell>
        <VoiceDashboardPage />
      </DashboardShell>
    );

    // Flag enabled -> still defaults to Mocked PTT, zero getUserMedia/start calls on mount
    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    expect(screen.getByTestId("submit-mock-voice-turn-btn")).toBeInTheDocument();
    expect(startSpy).not.toHaveBeenCalled();

    // Explicitly switch to Browser Microphone PTT
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));
    expect(screen.getByTestId("start-browser-recording-btn")).not.toBeDisabled();

    // Start recording -> immediate pulsing Mic Live (Local) in both page & DashboardShell
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-recording-live-banner")).toBeInTheDocument()
    );
    expect(screen.getByTestId("voice-status-badge")).toHaveTextContent(/Mic Live \(Local\)/i);

    // Manual Stop Recording -> enters Pending Confirmation with ZERO automatic uploads
    fireEvent.click(screen.getByTestId("stop-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-pending-clip-card")).toBeInTheDocument()
    );
    expect(turnPosts).toHaveLength(0);

    // Explicit Send Recorded Clip -> uploads once and clears Pending Confirmation
    fireEvent.click(screen.getByTestId("send-recorded-clip-btn"));
    await waitFor(() => expect(turnPosts).toHaveLength(1));
    expect(screen.queryByTestId("voice-pending-clip-card")).not.toBeInTheDocument();
    expect(screen.getByTestId("voice-task-draft-card")).toBeInTheDocument();

    // Timeout limit reached -> enters Pending Confirmation with ZERO automatic upload
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-recording-live-banner")).toBeInTheDocument()
    );
    const timeoutPcm = new Uint8Array(3200).fill(7);
    act(() => {
      capturedOnLimitReached?.({
        pcmBytes: timeoutPcm,
        sampleRateHz: 16000,
        channels: 1,
        sampleWidthBytes: 2,
        durationSeconds: 10,
        stoppedByLimit: true,
      });
    });
    await waitFor(() =>
      expect(screen.getByTestId("voice-pending-clip-card")).toHaveTextContent(
        /Recording limit reached/i
      )
    );
    expect(turnPosts).toHaveLength(1); // Still 1 — zero auto-upload on timeout!

    // Discard Clip zeroes pending PCM buffer without uploading
    fireEvent.click(screen.getByTestId("discard-recorded-clip-btn"));
    expect(screen.queryByTestId("voice-pending-clip-card")).not.toBeInTheDocument();
    expect(timeoutPcm.every((b) => b === 0)).toBe(true);
    expect(turnPosts).toHaveLength(1);

    // Unmount while actively recording calls abortAndDispose()
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-recording-live-banner")).toBeInTheDocument()
    );
    view.unmount();
    expect(abortSpy).toHaveBeenCalledTimes(1);
  });

  it("clears recording state and global Mic Live indicator on zero-sample automatic timeout", async () => {
    process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED = "true";

    let capturedOnLimitReached: ((clip: audioCapture.CapturedAudioClip | null) => void) | undefined;
    vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "start").mockImplementation(
      async function (this: audioCapture.BrowserAudioRecorder, opts) {
        capturedOnLimitReached = opts.onLimitReached;
        Object.defineProperty(this, "isRecording", { configurable: true, get: () => true });
      }
    );

    const turnPosts: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/jarvis/health")) {
        return new Response(
          JSON.stringify({ status: "ok", real_input_actions_enabled: false, autonomy_default: 1 }),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/approvals/pending")) {
        return new Response(JSON.stringify({ items: [], count: 0 }), { status: 200 });
      }
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: "armed",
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
        turnPosts.push(String(init.body));
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(
      <DashboardShell>
        <VoiceDashboardPage />
      </DashboardShell>
    );

    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-recording-live-banner")).toBeInTheDocument()
    );
    expect(screen.getByTestId("voice-status-badge")).toHaveTextContent(/Mic Live \(Local\)/i);

    act(() => {
      capturedOnLimitReached?.(null);
    });

    await waitFor(() =>
      expect(screen.queryByTestId("voice-recording-live-banner")).not.toBeInTheDocument()
    );
    expect(screen.getByTestId("voice-status-badge")).not.toHaveTextContent(/Mic Live \(Local\)/i);
    expect(screen.queryByTestId("voice-pending-clip-card")).not.toBeInTheDocument();
    expect(screen.getByTestId("voice-capture-error")).toHaveTextContent(/no audio samples/i);
    expect(turnPosts).toHaveLength(0);
  });

  it("aborts in-flight clip upload and prevents stale draft display when cloud consent is revoked mid-upload", async () => {
    process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED = "true";

    vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "start").mockImplementation(
      async function (this: audioCapture.BrowserAudioRecorder) {
        Object.defineProperty(this, "isRecording", { configurable: true, get: () => true });
      }
    );
    vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "stop").mockImplementation(
      function (this: audioCapture.BrowserAudioRecorder) {
        Object.defineProperty(this, "isRecording", { configurable: true, get: () => false });
        return {
          pcmBytes: new Uint8Array(3200).fill(3),
          sampleRateHz: 16000,
          channels: 1,
          sampleWidthBytes: 2,
          durationSeconds: 0.1,
          stoppedByLimit: false,
        };
      }
    );

    let cloudGranted = true;
    let uploadSignal: AbortSignal | undefined;
    let resolveUpload!: (res: Response) => void;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: "armed",
              consent: {
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                local_microphone_capture: true,
                send_audio_to_gemini: cloudGranted,
                emergency_stop_active: false,
                updated_at: "2027-01-01T18:00:00.000000+00:00",
              },
            })
          ),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/voice/turns") && init?.method === "POST") {
        uploadSignal = init.signal ?? undefined;
        return new Promise<Response>((resolve) => {
          resolveUpload = resolve;
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("stop-browser-recording-btn")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByTestId("stop-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("send-recorded-clip-btn")).toBeInTheDocument()
    );

    // Start upload
    fireEvent.click(screen.getByTestId("send-recorded-clip-btn"));
    await waitFor(() => expect(uploadSignal).toBeDefined());
    expect(uploadSignal!.aborted).toBe(false);

    // Simulate polled cloud consent revocation mid-upload
    cloudGranted = false;

    await waitFor(() => expect(uploadSignal!.aborted).toBe(true), { timeout: 4500 });

    // Even if a stale response resolves late, draft/turn output must NOT appear
    await act(async () => {
      resolveUpload(
        new Response(
          JSON.stringify({
            metadata: {
              turn_id: "turn-stale",
              session_id: "sess-ui-voice-1",
              task_id: "task-voice-1",
              status: "completed",
              reason_code: "turn_completed",
              provider_name: "gemini-live",
              model_name: "gemini-2.5-flash-native-audio-preview-12-2025",
              audio_bytes_sent: 3200,
              audio_bytes_received: 0,
              duration_ms: 100,
              latency_ms: 1,
              draft_created: true,
              error_message: null,
              started_at: "2027-01-01T18:00:00.000000+00:00",
              finished_at: "2027-01-01T18:00:01.000000+00:00",
            },
            redacted_user_transcript: "Stale transcript",
            redacted_assistant_reply: "Stale reply",
            task_draft: {
              draft_id: "draft-stale",
              session_id: "sess-ui-voice-1",
              task_id: "task-voice-1",
              redacted_task_description: "Stale draft",
              suggested_app: "Notes",
              requires_human_review: true,
              created_at: "2027-01-01T18:00:01.000000+00:00",
            },
          }),
          { status: 200 }
        )
      );
    });
    expect(screen.queryByTestId("voice-task-draft-card")).not.toBeInTheDocument();
  }, 10000);

  it("aborts active recording and pending permission immediately on global Emergency Stop even when backend fails", async () => {
    process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED = "true";

    const lateTrackStop = vi.fn();
    let resolveMedia!: (stream: MediaStream) => void;
    let firstCall = true;

    const getUserMedia = vi.fn(() => {
      if (firstCall) {
        firstCall = false;
        return Promise.resolve({
          getTracks: () => [{ stop: vi.fn() }],
        } as unknown as MediaStream);
      }
      return new Promise<MediaStream>((resolve) => {
        resolveMedia = resolve;
      });
    });

    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { mediaDevices: { getUserMedia } },
    });
    class FakeAudioContext {
      sampleRate = 16000;
      state = "running";
      audioWorklet = { addModule: vi.fn().mockResolvedValue(undefined) };
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
      close = vi.fn().mockResolvedValue(undefined);
    }
    class FakeAudioWorkletNode {
      port = { onmessage: null };
      disconnect = vi.fn();
    }
    Object.defineProperty(window, "AudioContext", { configurable: true, value: FakeAudioContext });
    Object.defineProperty(window, "AudioWorkletNode", {
      configurable: true,
      value: FakeAudioWorkletNode,
    });
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-estop");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/jarvis/health")) {
        return new Response(
          JSON.stringify({ status: "ok", real_input_actions_enabled: false, autonomy_default: 1 }),
          { status: 200 }
        );
      }
      if (url.includes("/api/jarvis/approvals/pending")) {
        return new Response(JSON.stringify({ items: [], count: 0 }), { status: 200 });
      }
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: "armed",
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
      if (url.includes("/emergency-stop")) {
        return new Response(
          JSON.stringify({ error_code: "BACKEND_UNREACHABLE", message: "Offline", detail: null }),
          { status: 502 }
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(
      <DashboardShell>
        <VoiceDashboardPage />
      </DashboardShell>
    );

    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));

    // 1) Active recording aborted immediately on clicking global Emergency Stop (before any backend HTTP)
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-recording-live-banner")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByTestId("global-emergency-stop-btn"));
    await waitFor(() =>
      expect(screen.queryByTestId("voice-recording-live-banner")).not.toBeInTheDocument()
    );
    expect(screen.getByTestId("voice-status-badge")).not.toHaveTextContent(/Mic Live \(Local\)/i);

    // Close modal without backend success
    fireEvent.click(screen.getByRole("button", { name: /^Cancel$/i }));

    // 2) Pending getUserMedia() aborted immediately on clicking global Emergency Stop
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByTestId("global-emergency-stop-btn"));

    await act(async () => {
      resolveMedia({
        getTracks: () => [{ stop: lateTrackStop }],
      } as unknown as MediaStream);
    });
    expect(lateTrackStop).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("voice-recording-live-banner")).not.toBeInTheDocument();
  });

  it("aborts active recording and zeroes pending clip on backend offline transition", async () => {
    process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED = "true";

    const pendingPcm = new Uint8Array(3200).fill(9);
    const abortSpy = vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "abortAndDispose");
    vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "start").mockImplementation(
      async function (this: audioCapture.BrowserAudioRecorder) {
        Object.defineProperty(this, "isRecording", { configurable: true, get: () => true });
      }
    );
    vi.spyOn(audioCapture.BrowserAudioRecorder.prototype, "stop").mockImplementation(
      function (this: audioCapture.BrowserAudioRecorder) {
        Object.defineProperty(this, "isRecording", { configurable: true, get: () => false });
        return {
          pcmBytes: pendingPcm,
          sampleRateHz: 16000,
          channels: 1,
          sampleWidthBytes: 2,
          durationSeconds: 0.1,
          stoppedByLimit: false,
        };
      }
    );

    let offline = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/jarvis/voice/status")) {
        if (offline) {
          return new Response(
            JSON.stringify({
              error_code: "BACKEND_UNREACHABLE",
              message: "Offline",
              detail: null,
            }),
            { status: 502 }
          );
        }
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: "armed",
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
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));

    // Record and enter Pending Confirmation
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("stop-browser-recording-btn")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByTestId("stop-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-pending-clip-card")).toBeInTheDocument()
    );

    // Transition to offline on next poll -> pending clip zeroed and discarded
    offline = true;
    await waitFor(
      () => expect(screen.queryByTestId("voice-pending-clip-card")).not.toBeInTheDocument(),
      { timeout: 4500 }
    );
    expect(pendingPcm.every((b) => b === 0)).toBe(true);

    // Also verify offline transition aborts an active browser recording
    offline = false;
    await waitFor(
      () => expect(screen.getByTestId("start-browser-recording-btn")).not.toBeDisabled(),
      { timeout: 4500 }
    );
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("voice-recording-live-banner")).toBeInTheDocument()
    );
    offline = true;
    await waitFor(
      () => expect(screen.queryByTestId("voice-recording-live-banner")).not.toBeInTheDocument(),
      { timeout: 4500 }
    );
    expect(abortSpy).toHaveBeenCalledTimes(1);
  }, 15000);

  it("releases late-arriving tracks on visibilitychange, unmount, and consent revocation while permission is pending", async () => {
    process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED = "true";

    let resolveMedia!: (stream: MediaStream) => void;
    const getUserMedia = vi.fn(
      () =>
        new Promise<MediaStream>((resolve) => {
          resolveMedia = resolve;
        })
    );
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { mediaDevices: { getUserMedia } },
    });
    class FakeAudioContext {
      sampleRate = 16000;
      state = "running";
      audioWorklet = { addModule: vi.fn().mockResolvedValue(undefined) };
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
      close = vi.fn().mockResolvedValue(undefined);
    }
    class FakeAudioWorkletNode {
      port = { onmessage: null };
      disconnect = vi.fn();
    }
    Object.defineProperty(window, "AudioContext", { configurable: true, value: FakeAudioContext });
    Object.defineProperty(window, "AudioWorkletNode", {
      configurable: true,
      value: FakeAudioWorkletNode,
    });
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-race");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    let localMicGranted = true;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/jarvis/voice/status")) {
        return new Response(
          JSON.stringify(
            makeVoiceSnapshot({
              state: "armed",
              consent: {
                session_id: "sess-ui-voice-1",
                task_id: "task-voice-1",
                local_microphone_capture: localMicGranted,
                send_audio_to_gemini: true,
                emergency_stop_active: false,
                updated_at: "2027-01-01T18:00:00.000000+00:00",
              },
            })
          ),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    // Case A: visibilitychange (tab hidden) while getUserMedia is pending
    const viewA = render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(1));

    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    Object.defineProperty(document, "hidden", { configurable: true, value: false });

    const trackStopA = vi.fn();
    await act(async () => {
      resolveMedia({ getTracks: () => [{ stop: trackStopA }] } as unknown as MediaStream);
    });
    expect(trackStopA).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("voice-recording-live-banner")).not.toBeInTheDocument();

    // Case B: polled consent revocation while getUserMedia is pending
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(2));

    localMicGranted = false;
    // Trigger status re-fetch via task_id input? Wait: input is disabled while busyAction="mic_start",
    // so re-render or wait? Instead trigger a fresh mount for Case C, and here test unmount while pending:
    const trackStopB = vi.fn();
    viewA.unmount();
    await act(async () => {
      resolveMedia({ getTracks: () => [{ stop: trackStopB }] } as unknown as MediaStream);
    });
    expect(trackStopB).toHaveBeenCalledTimes(1);

    // Case C: polled consent revocation during pending getUserMedia (using fake-timer poll or manual status transition)
    localMicGranted = true;
    const viewC = render(<VoiceDashboardPage />);
    await waitFor(() =>
      expect(screen.getByTestId("voice-capture-mode-selector")).toBeInTheDocument()
    );
    fireEvent.click(screen.getByLabelText(/Browser Microphone PTT/i));
    fireEvent.click(screen.getByTestId("start-browser-recording-btn"));
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(3));

    // Poll interval is 3000ms; switch localMicGranted=false and wait for next poll to trigger revocation effect
    localMicGranted = false;
    await waitFor(
      () => expect(screen.getByTestId("toggle-local-mic-consent")).toHaveTextContent(/Grant Local Mic/i),
      { timeout: 4500 }
    );
    const trackStopC = vi.fn();
    await act(async () => {
      resolveMedia({ getTracks: () => [{ stop: trackStopC }] } as unknown as MediaStream);
    });
    expect(trackStopC).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("voice-recording-live-banner")).not.toBeInTheDocument();
    viewC.unmount();
  }, 10000);
});
