/**
 * Bounded browser-side Web Audio PCM16 recorder using AudioWorkletNode ONLY.
 *
 * Safety & privacy guarantees:
 * - Never accesses navigator.mediaDevices unless start() is explicitly invoked.
 * - Fails closed with AudioCaptureUnsupportedError if AudioWorkletNode or
 *   navigator.mediaDevices.getUserMedia is unavailable (zero ScriptProcessorNode fallback).
 * - Resamples to 16 kHz mono pcm_s16le (2-byte frame-aligned), matching the frozen
 *   backend VoiceTurnRequest contract (<= 30s, <= 1,920,000 bytes).
 * - Safe against async permission races: if abortAndDispose() is called before
 *   getUserMedia() or audioWorklet.addModule() resolves, tracks are stopped immediately.
 * - Keeps audio strictly in memory and zeroes PCM buffers on discard/dispose.
 */

export const TARGET_SAMPLE_RATE_HZ = 16000 as const;
export const PCM_CHANNELS = 1 as const;
export const PCM_SAMPLE_WIDTH_BYTES = 2 as const;
export const MAX_TURN_DURATION_SECONDS = 30 as const;
export const MAX_TURN_AUDIO_BYTES = 1_920_000 as const;

const WORKLET_PROCESSOR_NAME = "jarvis-pcm-capture-processor";
const WORKLET_SOURCE = `
class JarvisPcmCaptureProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0];
    if (input && input[0] && input[0].length > 0) {
      const copy = new Float32Array(input[0].length);
      copy.set(input[0]);
      this.port.postMessage(copy, [copy.buffer]);
    }
    return true;
  }
}
registerProcessor("${WORKLET_PROCESSOR_NAME}", JarvisPcmCaptureProcessor);
`;

export class AudioCaptureError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.name = "AudioCaptureError";
    this.code = code;
  }
}

export class AudioCaptureUnsupportedError extends AudioCaptureError {
  constructor(message: string) {
    super("AUDIO_CAPTURE_UNSUPPORTED", message);
    this.name = "AudioCaptureUnsupportedError";
  }
}

export class AudioCapturePermissionError extends AudioCaptureError {
  constructor(message: string) {
    super("MICROPHONE_PERMISSION_DENIED", message);
    this.name = "AudioCapturePermissionError";
  }
}

export interface CapturedAudioClip {
  readonly pcmBytes: Uint8Array;
  readonly sampleRateHz: 16000;
  readonly channels: 1;
  readonly sampleWidthBytes: 2;
  readonly durationSeconds: number;
  readonly stoppedByLimit: boolean;
}

export interface StartCaptureOptions {
  readonly maxDurationSeconds: number;
  readonly onTick?: (elapsedSeconds: number) => void;
  readonly onLimitReached?: (clip: CapturedAudioClip | null) => void;
  readonly onError?: (err: AudioCaptureError) => void;
}

/** Check whether the browser microphone feature flag is explicitly enabled. */
export function isBrowserMicFeatureEnabled(): boolean {
  return process.env.NEXT_PUBLIC_JARVIS_BROWSER_MIC_ENABLED === "true";
}

/** Linearly downsample mono Float32 samples from inputSampleRate to 16 kHz Int16 PCM. */
export function downsampleFloat32ToPcm16(
  input: Float32Array,
  inputSampleRate: number,
  targetSampleRate: number = TARGET_SAMPLE_RATE_HZ
): Int16Array {
  if (input.length === 0 || inputSampleRate <= 0 || targetSampleRate <= 0) {
    return new Int16Array(0);
  }
  if (inputSampleRate === targetSampleRate) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i += 1) {
      const clamped = Math.max(-1, Math.min(1, input[i]));
      out[i] = clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff);
    }
    return out;
  }

  const ratio = inputSampleRate / targetSampleRate;
  const outputLength = Math.max(1, Math.floor(input.length / ratio));
  const out = new Int16Array(outputLength);
  for (let i = 0; i < outputLength; i += 1) {
    const srcPos = i * ratio;
    const idx0 = Math.floor(srcPos);
    const idx1 = Math.min(idx0 + 1, input.length - 1);
    const frac = srcPos - idx0;
    const sample = input[idx0] * (1 - frac) + input[idx1] * frac;
    const clamped = Math.max(-1, Math.min(1, sample));
    out[i] = clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff);
  }
  return out;
}

/** Encode a Uint8Array PCM buffer to standard base64 in chunks without blowing the call stack. */
export function encodePcmBytesToBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    const slice = bytes.subarray(offset, Math.min(offset + chunkSize, bytes.length));
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

/** Zero a PCM buffer in memory to minimize retention of captured audio. */
export function zeroPcmBytes(bytes: Uint8Array | null | undefined): void {
  if (bytes) {
    bytes.fill(0);
  }
}

export class BrowserAudioRecorder {
  private stream: MediaStream | null = null;
  private audioContext: AudioContext | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private workletNode: AudioWorkletNode | null = null;
  private chunks: Int16Array[] = [];
  private totalBytes = 0;
  private recording = false;
  private disposedOrAborted = false;
  private startSequence = 0;
  private startedAtMs = 0;
  private maxDurationSeconds = 10;
  private tickTimer: ReturnType<typeof setInterval> | null = null;
  private limitTimer: ReturnType<typeof setTimeout> | null = null;
  private onLimitReached: ((clip: CapturedAudioClip | null) => void) | null = null;

  get isRecording(): boolean {
    return this.recording;
  }

  async start(options: StartCaptureOptions): Promise<void> {
    if (this.recording) {
      throw new AudioCaptureError("ALREADY_RECORDING", "Recording is already active.");
    }
    const clampedMax = Math.min(
      MAX_TURN_DURATION_SECONDS,
      Math.max(1, Math.floor(options.maxDurationSeconds))
    );

    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices ||
      typeof navigator.mediaDevices.getUserMedia !== "function"
    ) {
      throw new AudioCaptureUnsupportedError(
        "Browser microphone capture requires navigator.mediaDevices.getUserMedia."
      );
    }

    const AudioCtxCtor =
      typeof window !== "undefined"
        ? window.AudioContext
        : (globalThis as unknown as { AudioContext?: typeof AudioContext }).AudioContext;
    const WorkletNodeCtor =
      typeof window !== "undefined"
        ? window.AudioWorkletNode
        : (globalThis as unknown as { AudioWorkletNode?: typeof AudioWorkletNode })
            .AudioWorkletNode;

    if (typeof AudioCtxCtor !== "function" || typeof WorkletNodeCtor !== "function") {
      throw new AudioCaptureUnsupportedError(
        "Browser microphone capture requires Web Audio API AudioWorkletNode support."
      );
    }

    this.disposedOrAborted = false;
    this.startSequence += 1;
    const mySeq = this.startSequence;
    this.maxDurationSeconds = clampedMax;
    this.onLimitReached = options.onLimitReached ?? null;
    this.clearBuffers();

    let acquiredStream: MediaStream | null = null;
    let createdContext: AudioContext | null = null;
    let workletBlobUrl: string | null = null;

    try {
      acquiredStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
        },
        video: false,
      });

      // Safe async race guard: if aborted/unmounted before permission resolved, release immediately.
      if (this.disposedOrAborted || mySeq !== this.startSequence) {
        this.stopStreamTracks(acquiredStream);
        return;
      }

      createdContext = new AudioCtxCtor();
      if (!createdContext.audioWorklet || typeof createdContext.audioWorklet.addModule !== "function") {
        throw new AudioCaptureUnsupportedError(
          "AudioContext.audioWorklet is unavailable in this browser."
        );
      }

      const blob = new Blob([WORKLET_SOURCE], { type: "application/javascript" });
      workletBlobUrl = URL.createObjectURL(blob);
      await createdContext.audioWorklet.addModule(workletBlobUrl);
      URL.revokeObjectURL(workletBlobUrl);
      workletBlobUrl = null;

      if (this.disposedOrAborted || mySeq !== this.startSequence) {
        this.stopStreamTracks(acquiredStream);
        await this.safeCloseContext(createdContext);
        return;
      }

      const source = createdContext.createMediaStreamSource(acquiredStream);
      const worklet = new WorkletNodeCtor(createdContext, WORKLET_PROCESSOR_NAME);
      const inputRate = createdContext.sampleRate || TARGET_SAMPLE_RATE_HZ;
      const maxAllowedBytes = Math.min(
        MAX_TURN_AUDIO_BYTES,
        clampedMax * TARGET_SAMPLE_RATE_HZ * PCM_CHANNELS * PCM_SAMPLE_WIDTH_BYTES
      );

      worklet.port.onmessage = (event: MessageEvent<Float32Array>) => {
        if (!this.recording || this.disposedOrAborted) return;
        const rawFloat = event.data;
        if (!(rawFloat instanceof Float32Array) || rawFloat.length === 0) return;

        const pcm16 = downsampleFloat32ToPcm16(rawFloat, inputRate, TARGET_SAMPLE_RATE_HZ);
        if (pcm16.length === 0) return;

        const remainingBytes = maxAllowedBytes - this.totalBytes;
        if (remainingBytes <= 0) {
          this.handleLimitReached();
          return;
        }

        const chunkBytes = pcm16.byteLength;
        if (chunkBytes > remainingBytes) {
          const allowedSamples = Math.floor(remainingBytes / PCM_SAMPLE_WIDTH_BYTES);
          if (allowedSamples > 0) {
            const trimmed = pcm16.slice(0, allowedSamples);
            this.chunks.push(trimmed);
            this.totalBytes += trimmed.byteLength;
          }
          pcm16.fill(0);
          this.handleLimitReached();
          return;
        }

        this.chunks.push(pcm16);
        this.totalBytes += chunkBytes;
        if (this.totalBytes >= maxAllowedBytes) {
          this.handleLimitReached();
        }
      };

      source.connect(worklet);

      this.stream = acquiredStream;
      this.audioContext = createdContext;
      this.sourceNode = source;
      this.workletNode = worklet;
      this.recording = true;
      this.startedAtMs = Date.now();

      options.onTick?.(0);
      this.tickTimer = setInterval(() => {
        if (!this.recording) return;
        const elapsed = Math.min(
          clampedMax,
          Math.floor((Date.now() - this.startedAtMs) / 1000)
        );
        options.onTick?.(elapsed);
      }, 250);

      this.limitTimer = setTimeout(() => {
        if (this.recording) {
          this.handleLimitReached();
        }
      }, clampedMax * 1000);
    } catch (err) {
      if (workletBlobUrl) {
        URL.revokeObjectURL(workletBlobUrl);
      }
      this.stopStreamTracks(acquiredStream);
      if (createdContext) {
        await this.safeCloseContext(createdContext);
      }
      this.clearBuffers();
      if (err instanceof AudioCaptureError) {
        throw err;
      }
      const domErr = err as { name?: string; message?: string } | null;
      if (domErr?.name === "NotAllowedError" || domErr?.name === "PermissionDeniedError") {
        throw new AudioCapturePermissionError(
          "Browser microphone permission was denied by the user."
        );
      }
      if (domErr?.name === "NotFoundError") {
        throw new AudioCaptureError(
          "MICROPHONE_NOT_FOUND",
          "No audio input device was found."
        );
      }
      throw new AudioCaptureError(
        "AUDIO_CAPTURE_FAILED",
        domErr?.message || "Failed to start browser microphone capture."
      );
    }
  }

  /** Stop recording immediately, release microphone hardware, and return in-memory PCM clip. */
  stop(stoppedByLimit = false): CapturedAudioClip | null {
    if (!this.recording) {
      return null;
    }
    this.recording = false;
    this.clearTimers();
    this.teardownAudioGraph();

    const merged = this.buildMergedPcmBytes();
    this.clearBuffers();
    if (merged.byteLength === 0) {
      return null;
    }
    const durationSeconds =
      merged.byteLength /
      (TARGET_SAMPLE_RATE_HZ * PCM_CHANNELS * PCM_SAMPLE_WIDTH_BYTES);
    return {
      pcmBytes: merged,
      sampleRateHz: TARGET_SAMPLE_RATE_HZ,
      channels: PCM_CHANNELS,
      sampleWidthBytes: PCM_SAMPLE_WIDTH_BYTES,
      durationSeconds,
      stoppedByLimit,
    };
  }

  /** Immediately abort any active or pending capture, release tracks, and zero buffers. */
  abortAndDispose(): void {
    this.disposedOrAborted = true;
    this.startSequence += 1;
    this.recording = false;
    this.onLimitReached = null;
    this.clearTimers();
    this.teardownAudioGraph();
    this.clearBuffers();
  }

  private handleLimitReached(): void {
    const callback = this.onLimitReached;
    this.onLimitReached = null;
    const clip = this.stop(true);
    if (callback) {
      callback(clip);
    }
  }

  private buildMergedPcmBytes(): Uint8Array {
    if (this.totalBytes <= 0 || this.chunks.length === 0) {
      return new Uint8Array(0);
    }
    const alignedLength = this.totalBytes - (this.totalBytes % PCM_SAMPLE_WIDTH_BYTES);
    const out = new Uint8Array(alignedLength);
    let offset = 0;
    for (const chunk of this.chunks) {
      const view = new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength);
      const copyLen = Math.min(view.byteLength, alignedLength - offset);
      if (copyLen <= 0) break;
      out.set(view.subarray(0, copyLen), offset);
      offset += copyLen;
    }
    return out;
  }

  private clearTimers(): void {
    if (this.tickTimer !== null) {
      clearInterval(this.tickTimer);
      this.tickTimer = null;
    }
    if (this.limitTimer !== null) {
      clearTimeout(this.limitTimer);
      this.limitTimer = null;
    }
  }

  private clearBuffers(): void {
    for (const chunk of this.chunks) {
      chunk.fill(0);
    }
    this.chunks = [];
    this.totalBytes = 0;
  }

  private stopStreamTracks(stream: MediaStream | null): void {
    if (!stream) return;
    try {
      for (const track of stream.getTracks()) {
        track.stop();
      }
    } catch {
      // Best-effort hardware release.
    }
  }

  private async safeCloseContext(ctx: AudioContext | null): Promise<void> {
    if (!ctx) return;
    try {
      if (ctx.state !== "closed") {
        await ctx.close();
      }
    } catch {
      // Ignore secondary AudioContext close errors.
    }
  }

  private teardownAudioGraph(): void {
    if (this.workletNode) {
      try {
        this.workletNode.port.onmessage = null;
        this.workletNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this.workletNode = null;
    }
    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this.sourceNode = null;
    }
    const streamToStop = this.stream;
    this.stream = null;
    this.stopStreamTracks(streamToStop);

    const ctxToClose = this.audioContext;
    this.audioContext = null;
    void this.safeCloseContext(ctxToClose);
  }
}
