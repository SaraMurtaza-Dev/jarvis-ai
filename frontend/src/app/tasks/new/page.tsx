"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { JarvisApiError, submitTask } from "@/lib/api-client";
import { writeActiveTaskRef } from "@/lib/session-ref";
import { consumeVoiceDraftRef } from "@/lib/voice-draft-ref";
import type { AllowedAction, SubmitTaskRequest } from "@/lib/types";

const SAFE_ACTIONS: readonly { value: AllowedAction; label: string }[] = [
  { value: "noop", label: "noop (no-op verification)" },
  { value: "wait", label: "wait (bounded pause)" },
  { value: "focus_app", label: "focus_app (activate authorized app)" },
];

export default function NewTaskPage() {
  const router = useRouter();

  const [taskId, setTaskId] = useState(() => `task-${Date.now().toString(36)}`);
  const [sessionId, setSessionId] = useState("");
  const [taskDescription, setTaskDescription] = useState("");
  const [authorizedBy, setAuthorizedBy] = useState("human-operator");
  const [authorizedApp, setAuthorizedApp] = useState("Calculator");
  const [authorizedBundleId, setAuthorizedBundleId] = useState("com.apple.calculator");
  const [allowedAppsRaw, setAllowedAppsRaw] = useState("Calculator");
  const [allowedActions, setAllowedActions] = useState<AllowedAction[]>(["noop", "wait"]);
  const [explicitHumanAuth, setExplicitHumanAuth] = useState(false);

  const [autonomyLevel, setAutonomyLevel] = useState<1 | 2>(1);
  const [explicitLevel2OptIn, setExplicitLevel2OptIn] = useState(false);
  const [maxStepsRaw, setMaxStepsRaw] = useState("");
  const [maxPlanStepsRaw, setMaxPlanStepsRaw] = useState("5");

  const [submitting, setSubmitting] = useState(false);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [apiError, setApiError] = useState<JarvisApiError | null>(null);
  const [loadedDraftId, setLoadedDraftId] = useState<string | null>(null);

  useEffect(() => {
    const draft = consumeVoiceDraftRef();
    if (!draft) return;
    setTaskDescription(draft.redactedTaskDescription);
    if (draft.suggestedApp) {
      setAuthorizedApp(draft.suggestedApp);
      setAllowedAppsRaw(draft.suggestedApp);
    }
    // Never auto-authorize or auto-submit a voice-drafted task.
    setExplicitHumanAuth(false);
    setLoadedDraftId(draft.draftId);
  }, []);

  const toggleAction = (action: AllowedAction) => {
    setAllowedActions((prev) =>
      prev.includes(action) ? prev.filter((a) => a !== action) : [...prev, action]
    );
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitting) return;

    setValidationError(null);
    setApiError(null);

    const trimmedTaskId = taskId.trim();
    const trimmedDesc = taskDescription.trim();
    const trimmedAuthBy = authorizedBy.trim();
    const trimmedApp = authorizedApp.trim();
    const trimmedBundle = authorizedBundleId.trim();
    const parsedAllowedApps = allowedAppsRaw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    if (!trimmedTaskId || !trimmedDesc || !trimmedAuthBy || !trimmedApp || !trimmedBundle) {
      setValidationError("All required task and authorization fields must be non-blank.");
      return;
    }
    if (parsedAllowedApps.length === 0) {
      setValidationError("Specify at least one allowed application.");
      return;
    }
    if (allowedActions.length === 0) {
      setValidationError("Select at least one allowed action (noop, wait, or focus_app).");
      return;
    }
    if (!explicitHumanAuth) {
      setValidationError("Explicit human authorization must be confirmed before submission.");
      return;
    }

    let parsedMaxSteps: number | null = null;
    if (maxStepsRaw.trim()) {
      const n = Number(maxStepsRaw.trim());
      if (!Number.isInteger(n) || n < 1) {
        setValidationError("max_steps must be a positive integer >= 1.");
        return;
      }
      parsedMaxSteps = n;
    }

    let parsedMaxPlanSteps: number | null = null;
    if (autonomyLevel === 2) {
      if (!explicitLevel2OptIn) {
        setValidationError("Level 2 bounded planning requires explicit Level 2 opt-in.");
        return;
      }
      const n = Number(maxPlanStepsRaw.trim());
      if (!Number.isInteger(n) || n < 1 || n > 100) {
        setValidationError("max_plan_steps must be an integer between 1 and 100.");
        return;
      }
      parsedMaxPlanSteps = n;
    }

    const payload: SubmitTaskRequest = {
      task_id: trimmedTaskId,
      session_id: sessionId.trim() || null,
      task_description: trimmedDesc,
      authorized_by: trimmedAuthBy,
      authorized_app: trimmedApp,
      authorized_bundle_id: trimmedBundle,
      allowed_apps: parsedAllowedApps,
      allowed_actions: allowedActions,
      explicit_human_authorization: true,
      autonomy_level: autonomyLevel,
      explicit_level2_opt_in: autonomyLevel === 2 ? true : false,
      max_steps: parsedMaxSteps,
      max_plan_steps: autonomyLevel === 2 ? parsedMaxPlanSteps : null,
    };

    setSubmitting(true);
    try {
      const resp = await submitTask(payload);
      writeActiveTaskRef({ taskId: resp.task_id, sessionId: resp.session_id });
      router.push(`/tasks/${encodeURIComponent(resp.task_id)}`);
    } catch (err) {
      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
            status: 0,
            errorCode: "UNEXPECTED_ERROR",
            message: "Failed to submit task.",
          });
      setApiError(apiErr);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-white">
          Submit Supervised Task
        </h1>
        <p className="mt-1 text-sm text-slate-400">
          Submit a single-agent supervised task to the local FastAPI control plane. Level 1
          (per-action approval) is the default. Real mouse/keyboard input remains disabled.
        </p>
      </div>

      {loadedDraftId && (
        <div
          role="status"
          data-testid="voice-draft-loaded-banner"
          className="rounded-xl border border-sky-700/70 bg-sky-950/40 p-4 text-sm text-sky-200"
        >
          Loaded non-authoritative voice draft{" "}
          <span className="font-mono font-semibold">{loadedDraftId}</span>. Review all
          fields and explicitly confirm human authorization before submitting.
        </div>
      )}

      {validationError && (
        <div
          role="alert"
          className="rounded-xl border border-amber-700/80 bg-amber-950/40 p-4 text-sm text-amber-200"
        >
          {validationError}
        </div>
      )}

      {apiError && (
        <div
          role="alert"
          className="rounded-xl border border-rose-700/80 bg-rose-950/40 p-4 text-sm text-rose-200"
        >
          <p className="font-semibold">
            {apiError.isOffline
              ? "Local FastAPI backend offline"
              : `Submission rejected (${apiError.errorCode})`}
          </p>
          <p className="mt-1 text-xs text-rose-300">{apiError.message}</p>
        </div>
      )}

      <form
        onSubmit={handleSubmit}
        className="space-y-5 rounded-2xl border border-slate-800 bg-slate-900/70 p-6"
      >
        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <label htmlFor="task-id" className="block text-xs font-medium text-slate-300">
              Task ID *
            </label>
            <input
              id="task-id"
              type="text"
              value={taskId}
              onChange={(e) => setTaskId(e.target.value)}
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-sm text-white"
            />
          </div>
          <div>
            <label htmlFor="session-id" className="block text-xs font-medium text-slate-300">
              Session ID (optional)
            </label>
            <input
              id="session-id"
              type="text"
              value={sessionId}
              onChange={(e) => setSessionId(e.target.value)}
              disabled={submitting}
              placeholder="Auto-generated if blank"
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-sm text-white placeholder:text-slate-500"
            />
          </div>
        </div>

        <div>
          <label htmlFor="task-desc" className="block text-xs font-medium text-slate-300">
            Task Description *
          </label>
          <textarea
            id="task-desc"
            rows={3}
            value={taskDescription}
            onChange={(e) => setTaskDescription(e.target.value)}
            disabled={submitting}
            placeholder="Describe the bounded task to supervise…"
            className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white placeholder:text-slate-500"
          />
        </div>

        <div className="grid gap-4 sm:grid-cols-3">
          <div>
            <label htmlFor="authorized-by" className="block text-xs font-medium text-slate-300">
              Authorized By *
            </label>
            <input
              id="authorized-by"
              type="text"
              value={authorizedBy}
              onChange={(e) => setAuthorizedBy(e.target.value)}
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
          </div>
          <div>
            <label htmlFor="authorized-app" className="block text-xs font-medium text-slate-300">
              Authorized App *
            </label>
            <input
              id="authorized-app"
              type="text"
              value={authorizedApp}
              onChange={(e) => setAuthorizedApp(e.target.value)}
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
          </div>
          <div>
            <label
              htmlFor="authorized-bundle"
              className="block text-xs font-medium text-slate-300"
            >
              Authorized Bundle ID *
            </label>
            <input
              id="authorized-bundle"
              type="text"
              value={authorizedBundleId}
              onChange={(e) => setAuthorizedBundleId(e.target.value)}
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
            />
          </div>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <label htmlFor="allowed-apps" className="block text-xs font-medium text-slate-300">
              Allowed Apps (comma-separated) *
            </label>
            <input
              id="allowed-apps"
              type="text"
              value={allowedAppsRaw}
              onChange={(e) => setAllowedAppsRaw(e.target.value)}
              disabled={submitting}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
          </div>
          <div>
            <label htmlFor="max-steps" className="block text-xs font-medium text-slate-300">
              Max Steps Override (optional)
            </label>
            <input
              id="max-steps"
              type="number"
              min={1}
              value={maxStepsRaw}
              onChange={(e) => setMaxStepsRaw(e.target.value)}
              disabled={submitting}
              placeholder="Uses backend setting if blank"
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white placeholder:text-slate-500"
            />
          </div>
        </div>

        <fieldset className="rounded-xl border border-slate-800 bg-slate-950/60 p-4">
          <legend className="px-1 text-xs font-semibold uppercase tracking-wider text-slate-400">
            Allowed Desktop Actions (click &amp; type_text hard-disabled)
          </legend>
          <div className="mt-2 flex flex-wrap gap-4">
            {SAFE_ACTIONS.map((item) => (
              <label
                key={item.value}
                className="flex items-center gap-2 text-sm text-slate-200"
              >
                <input
                  type="checkbox"
                  checked={allowedActions.includes(item.value)}
                  disabled={submitting}
                  onChange={() => toggleAction(item.value)}
                  className="h-4 w-4 rounded border-slate-600 bg-slate-900"
                />
                <span>{item.label}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <fieldset className="rounded-xl border border-slate-800 bg-slate-950/60 p-4">
          <legend className="px-1 text-xs font-semibold uppercase tracking-wider text-slate-400">
            Autonomy Level
          </legend>
          <div className="mt-2 flex flex-wrap gap-6 text-sm text-slate-200">
            <label className="flex items-center gap-2">
              <input
                type="radio"
                name="autonomy_level"
                checked={autonomyLevel === 1}
                disabled={submitting}
                onChange={() => {
                  setAutonomyLevel(1);
                  setExplicitLevel2OptIn(false);
                }}
              />
              <span>Level 1 — Per-action approval (Default)</span>
            </label>
            <label className="flex items-center gap-2">
              <input
                type="radio"
                name="autonomy_level"
                checked={autonomyLevel === 2}
                disabled={submitting}
                onChange={() => setAutonomyLevel(2)}
              />
              <span>Level 2 — Bounded multi-step plan (Explicit Opt-In)</span>
            </label>
          </div>

          {autonomyLevel === 2 && (
            <div className="mt-4 space-y-3 border-t border-slate-800 pt-3">
              <label className="flex items-center gap-2 text-sm text-amber-200">
                <input
                  type="checkbox"
                  checked={explicitLevel2OptIn}
                  disabled={submitting}
                  onChange={(e) => setExplicitLevel2OptIn(e.target.checked)}
                />
                <span>I explicitly opt in to Level 2 bounded multi-step planning for this task</span>
              </label>
              <div className="max-w-xs">
                <label
                  htmlFor="max-plan-steps"
                  className="block text-xs font-medium text-slate-300"
                >
                  Max Plan Steps (1–100) *
                </label>
                <input
                  id="max-plan-steps"
                  type="number"
                  min={1}
                  max={100}
                  value={maxPlanStepsRaw}
                  onChange={(e) => setMaxPlanStepsRaw(e.target.value)}
                  disabled={submitting}
                  className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-white"
                />
              </div>
            </div>
          )}
        </fieldset>

        <label className="flex items-start gap-2.5 rounded-xl border border-emerald-800/60 bg-emerald-950/30 p-3.5 text-sm text-emerald-200">
          <input
            type="checkbox"
            checked={explicitHumanAuth}
            disabled={submitting}
            onChange={(e) => setExplicitHumanAuth(e.target.checked)}
            className="mt-0.5 h-4 w-4"
          />
          <span>
            I explicitly authorize JARVIS to supervise this task within the selected app and
            action boundaries (human approval remains required before execution).
          </span>
        </label>

        <div className="flex items-center justify-end gap-3">
          <button
            type="submit"
            disabled={submitting}
            className="rounded-lg bg-sky-600 px-5 py-2 text-sm font-semibold text-white hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting ? "Submitting…" : "Submit Task"}
          </button>
        </div>
      </form>
    </div>
  );
}
