/** Non-sensitive active-task reference helper backed by browser sessionStorage.
 *
 * Stores ONLY `{ taskId, sessionId }` for browser-refresh recovery on non-task routes.
 * Never stores API tokens, secrets, or approval state.
 */

const STORAGE_KEY = "jarvis.activeTaskRef";

export interface ActiveTaskRef {
  readonly taskId: string;
  readonly sessionId: string;
}

export function readActiveTaskRef(): ActiveTaskRef | null {
  if (typeof window === "undefined" || !window.sessionStorage) {
    return null;
  }
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      typeof (parsed as ActiveTaskRef).taskId !== "string" ||
      typeof (parsed as ActiveTaskRef).sessionId !== "string"
    ) {
      window.sessionStorage.removeItem(STORAGE_KEY);
      return null;
    }
    const taskId = (parsed as ActiveTaskRef).taskId.trim();
    const sessionId = (parsed as ActiveTaskRef).sessionId.trim();
    if (!taskId || !sessionId) {
      window.sessionStorage.removeItem(STORAGE_KEY);
      return null;
    }
    return { taskId, sessionId };
  } catch {
    try {
      window.sessionStorage.removeItem(STORAGE_KEY);
    } catch {
      // Ignore storage access failures.
    }
    return null;
  }
}

export function writeActiveTaskRef(ref: ActiveTaskRef): void {
  if (typeof window === "undefined" || !window.sessionStorage) {
    return;
  }
  const taskId = ref.taskId.trim();
  const sessionId = ref.sessionId.trim();
  if (!taskId || !sessionId) {
    return;
  }
  try {
    window.sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ taskId, sessionId })
    );
  } catch {
    // Ignore quota or privacy-mode storage errors.
  }
}

export function clearActiveTaskRef(): void {
  if (typeof window === "undefined" || !window.sessionStorage) {
    return;
  }
  try {
    window.sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Ignore storage access failures.
  }
}
