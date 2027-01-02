import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AudioCapturePermissionError,
  AudioCaptureUnsupportedError,
  BrowserAudioRecorder,
  MAX_TURN_AUDIO_BYTES,
  TARGET_SAMPLE_RATE_HZ,
  downsampleFloat32ToPcm16,
  encodePcmBytesToBase64,
  zeroPcmBytes,
  type CapturedAudioClip,
} from "@/lib/audio-capture";

function installMockWebAudio(options: {
  sampleRate?: number;
  getUserMedia?: () => Promise<MediaStream>;
  withWorklet?: boolean;
}) {
  const trackStop = vi.fn();
  const fakeStream = {
    getTracks: () => [{ stop: trackStop }],
  } as unknown as MediaStream;

  const getUserMedia =
    options.getUserMedia ?? vi.fn().mockResolvedValue(fakeStream);

  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      mediaDevices: { getUserMedia },
    },
  });

  const addModule = vi.fn().mockResolvedValue(undefined);
  const closeCtx = vi.fn().mockResolvedValue(undefined);
  const disconnectSource = vi.fn();
  const connectSource = vi.fn();
  const disconnectWorklet = vi.fn();

  let workletOnMessage: ((ev: MessageEvent<Float32Array>) => void) | null = null;

  class FakeAudioContext {
    sampleRate = options.sampleRate ?? 48000;
    state = "running";
    audioWorklet = options.withWorklet === false ? undefined : { addModule };
    createMediaStreamSource = vi.fn(() => ({
      connect: connectSource,
      disconnect: disconnectSource,
    }));
    close = closeCtx;
  }

  class FakeAudioWorkletNode {
    port = {
      set onmessage(fn: ((ev: MessageEvent<Float32Array>) => void) | null) {
        workletOnMessage = fn;
      },
      get onmessage() {
        return workletOnMessage;
      },
    };
    disconnect = disconnectWorklet;
  }

  Object.defineProperty(window, "AudioContext", {
    configurable: true,
    value: FakeAudioContext,
  });
  Object.defineProperty(window, "AudioWorkletNode", {
    configurable: true,
    value: options.withWorklet === false ? undefined : FakeAudioWorkletNode,
  });

  const createObjectURL = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-worklet");
  const revokeObjectURL = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

  return {
    trackStop,
    getUserMedia,
    addModule,
    closeCtx,
    disconnectSource,
    disconnectWorklet,
    createObjectURL,
    revokeObjectURL,
    emitSamples: (samples: Float32Array) => {
      workletOnMessage?.({ data: samples } as MessageEvent<Float32Array>);
    },
  };
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("M11 Phase 5C AudioCapture (AudioWorkletNode-only)", () => {
  it("downsamples 48 kHz mono Float32 to 16 kHz Int16 PCM with 2-byte alignment", () => {
    const input = new Float32Array(4800); // 0.1s at 48 kHz
    input.fill(0.5);
    const out = downsampleFloat32ToPcm16(input, 48000, TARGET_SAMPLE_RATE_HZ);
    expect(out.length).toBe(1600); // 0.1s at 16 kHz
    expect(out.byteLength).toBe(3200);
    expect(out.byteLength % 2).toBe(0);
    expect(out[0]).toBeGreaterThan(16000);

    const bytes = new Uint8Array(out.buffer, out.byteOffset, out.byteLength);
    expect(encodePcmBytesToBase64(bytes).length).toBeGreaterThan(0);
    zeroPcmBytes(bytes);
    expect(bytes.every((b) => b === 0)).toBe(true);
  });

  it("fails closed with AudioCaptureUnsupportedError when AudioWorkletNode is missing", async () => {
    installMockWebAudio({ withWorklet: false });
    const recorder = new BrowserAudioRecorder();
    await expect(recorder.start({ maxDurationSeconds: 10 })).rejects.toBeInstanceOf(
      AudioCaptureUnsupportedError
    );
    expect(recorder.isRecording).toBe(false);
  });

  it("maps NotAllowedError to AudioCapturePermissionError cleanly", async () => {
    const denied = Object.assign(new Error("Permission denied"), {
      name: "NotAllowedError",
    });
    installMockWebAudio({
      getUserMedia: vi.fn().mockRejectedValue(denied),
    });
    const recorder = new BrowserAudioRecorder();
    await expect(recorder.start({ maxDurationSeconds: 10 })).rejects.toBeInstanceOf(
      AudioCapturePermissionError
    );
    expect(recorder.isRecording).toBe(false);
  });

  it("captures PCM16, stops tracks & AudioContext immediately on stop(), and revokes Blob URL", async () => {
    const mocks = installMockWebAudio({ sampleRate: 48000 });
    const recorder = new BrowserAudioRecorder();

    await recorder.start({ maxDurationSeconds: 10 });
    expect(recorder.isRecording).toBe(true);
    expect(mocks.revokeObjectURL).toHaveBeenCalledWith("blob:mock-worklet");

    const samples = new Float32Array(4800).fill(0.25);
    mocks.emitSamples(samples);

    const clip = recorder.stop(false);
    expect(recorder.isRecording).toBe(false);
    expect(clip).not.toBeNull();
    expect(clip!.sampleRateHz).toBe(16000);
    expect(clip!.channels).toBe(1);
    expect(clip!.pcmBytes.byteLength).toBe(3200);
    expect(clip!.stoppedByLimit).toBe(false);
    expect(mocks.trackStop).toHaveBeenCalledTimes(1);
    expect(mocks.closeCtx).toHaveBeenCalledTimes(1);
  });

  it("immediately releases late-resolved MediaStream tracks if aborted during getUserMedia()", async () => {
    let resolveMedia!: (s: MediaStream) => void;
    const lateTrackStop = vi.fn();
    const lateStream = {
      getTracks: () => [{ stop: lateTrackStop }],
    } as unknown as MediaStream;

    installMockWebAudio({
      getUserMedia: () =>
        new Promise<MediaStream>((resolve) => {
          resolveMedia = resolve;
        }),
    });

    const recorder = new BrowserAudioRecorder();
    const startPromise = recorder.start({ maxDurationSeconds: 10 });

    // Abort/unmount BEFORE permission resolves
    recorder.abortAndDispose();
    resolveMedia(lateStream);
    await startPromise;

    expect(recorder.isRecording).toBe(false);
    expect(lateTrackStop).toHaveBeenCalledTimes(1);
  });

  it("auto-stops cleanly on maxDurationSeconds limit with stoppedByLimit=true", async () => {
    vi.useFakeTimers();
    const mocks = installMockWebAudio({ sampleRate: 16000 });
    const onLimitReached = vi.fn();
    const recorder = new BrowserAudioRecorder();

    await recorder.start({
      maxDurationSeconds: 2,
      onLimitReached,
    });
    mocks.emitSamples(new Float32Array(1600).fill(0.1));

    vi.advanceTimersByTime(2000);

    expect(recorder.isRecording).toBe(false);
    expect(mocks.trackStop).toHaveBeenCalledTimes(1);
    expect(onLimitReached).toHaveBeenCalledTimes(1);
    const clip = onLimitReached.mock.calls[0][0] as CapturedAudioClip;
    expect(clip.stoppedByLimit).toBe(true);
    expect(clip.pcmBytes.byteLength).toBeLessThanOrEqual(MAX_TURN_AUDIO_BYTES);
  });

  it("invokes onLimitReached(null) on zero-sample timeout and releases hardware cleanly", async () => {
    vi.useFakeTimers();
    const mocks = installMockWebAudio({ sampleRate: 16000 });
    const onLimitReached = vi.fn();
    const recorder = new BrowserAudioRecorder();

    await recorder.start({
      maxDurationSeconds: 2,
      onLimitReached,
    });

    // No samples emitted before timeout expires
    vi.advanceTimersByTime(2000);

    expect(recorder.isRecording).toBe(false);
    expect(mocks.trackStop).toHaveBeenCalledTimes(1);
    expect(mocks.closeCtx).toHaveBeenCalledTimes(1);
    expect(onLimitReached).toHaveBeenCalledTimes(1);
    expect(onLimitReached).toHaveBeenCalledWith(null);
  });
});
