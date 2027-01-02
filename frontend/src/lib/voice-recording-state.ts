/**
 * Lightweight in-memory pub/sub store synchronizing local browser microphone
 * recording state between /voice and DashboardShell.
 *
 * Holds ZERO audio bytes and NEVER writes to localStorage or sessionStorage.
 */

export interface LocalVoiceRecordingState {
  readonly isRecordingLocal: boolean;
  readonly elapsedSeconds: number;
  readonly maxSeconds: number;
}

const DEFAULT_STATE: LocalVoiceRecordingState = {
  isRecordingLocal: false,
  elapsedSeconds: 0,
  maxSeconds: 0,
};

type StateListener = (state: LocalVoiceRecordingState) => void;
type AbortHandler = () => void;

let currentState: LocalVoiceRecordingState = DEFAULT_STATE;
const stateListeners = new Set<StateListener>();
let activeAbortHandler: AbortHandler | null = null;

export function getLocalVoiceRecordingState(): LocalVoiceRecordingState {
  return currentState;
}

export function setLocalVoiceRecordingState(next: LocalVoiceRecordingState): void {
  currentState = next;
  for (const listener of stateListeners) {
    listener(currentState);
  }
}

export function resetLocalVoiceRecordingState(): void {
  setLocalVoiceRecordingState(DEFAULT_STATE);
}

export function subscribeLocalVoiceRecordingState(listener: StateListener): () => void {
  stateListeners.add(listener);
  return () => {
    stateListeners.delete(listener);
  };
}

export function registerLocalRecordingAbortHandler(handler: AbortHandler | null): () => void {
  activeAbortHandler = handler;
  return () => {
    if (activeAbortHandler === handler) {
      activeAbortHandler = null;
    }
  };
}

/** Immediately abort any active local browser recording (e.g., on global Emergency Stop). */
export function abortActiveLocalRecording(): void {
  if (activeAbortHandler) {
    try {
      activeAbortHandler();
    } catch {
      // Fail safe: always reset visible state even if abort handler throws.
    }
  }
  resetLocalVoiceRecordingState();
}
