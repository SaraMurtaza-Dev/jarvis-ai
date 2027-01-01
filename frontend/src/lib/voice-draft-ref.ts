/**
 * Ephemeral browser sessionStorage handoff for a non-authoritative VoiceTaskDraft.
 *
 * Strictly one-shot: consumed and cleared when /tasks/new mounts, prefilling only
 * editable description/app fields while keeping explicit_human_authorization=false.
 */

import type { VoiceTaskDraft } from "@/lib/types";

const STORAGE_KEY = "jarvis.voiceTaskDraft.v1";

export interface VoiceDraftHandoff {
  readonly draftId: string;
  readonly redactedTaskDescription: string;
  readonly suggestedApp: string | null;
}

export function writeVoiceDraftRef(draft: VoiceTaskDraft): void {
  if (typeof window === "undefined") return;
  try {
    const payload: VoiceDraftHandoff = {
      draftId: draft.draft_id,
      redactedTaskDescription: draft.redacted_task_description,
      suggestedApp: draft.suggested_app,
    };
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
  } catch {
    // Ignore storage quota/privacy-mode errors.
  }
}

export function consumeVoiceDraftRef(): VoiceDraftHandoff | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    window.sessionStorage.removeItem(STORAGE_KEY);
    const parsed = JSON.parse(raw) as Partial<VoiceDraftHandoff>;
    if (
      typeof parsed?.draftId === "string" &&
      parsed.draftId.trim() &&
      typeof parsed?.redactedTaskDescription === "string" &&
      parsed.redactedTaskDescription.trim()
    ) {
      return {
        draftId: parsed.draftId.trim(),
        redactedTaskDescription: parsed.redactedTaskDescription.trim(),
        suggestedApp:
          typeof parsed.suggestedApp === "string" && parsed.suggestedApp.trim()
            ? parsed.suggestedApp.trim()
            : null,
      };
    }
    return null;
  } catch {
    return null;
  }
}

export function clearVoiceDraftRef(): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Ignore storage errors.
  }
}
