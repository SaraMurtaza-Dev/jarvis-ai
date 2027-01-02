/** Pure server-side security helpers for the local Next.js BFF proxy. */

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
const DEFAULT_BACKEND_URL = "http://127.0.0.1:8765";

/** Max POST body bytes accepted by the BFF proxy (2.6M base64 PCM + JSON envelope). */
export const MAX_BFF_REQUEST_BODY_BYTES = 2_700_000;

export interface RouteAllowlistResult {
  readonly allowed: boolean;
  readonly statusCode: 200 | 404 | 405;
  readonly reason: string;
}

/** Validate that the upstream FastAPI base URL strictly targets local loopback. */
export function resolveLoopbackBackendUrl(rawUrl?: string | null): string {
  const candidate = (rawUrl ?? "").trim() || DEFAULT_BACKEND_URL;
  let parsed: URL;
  try {
    parsed = new URL(candidate);
  } catch {
    throw new Error("JARVIS_API_BASE_URL is not a valid URL.");
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error("JARVIS_API_BASE_URL must use http or https.");
  }

  const host = parsed.hostname.toLowerCase();
  if (!LOOPBACK_HOSTS.has(host)) {
    throw new Error(
      `JARVIS_API_BASE_URL host '${host}' is not loopback; non-loopback targets are prohibited.`
    );
  }

  return parsed.origin;
}

/** Parse hostname from an HTTP Host header and confirm it is loopback. */
export function isLoopbackHostHeader(hostHeader: string | null): boolean {
  if (!hostHeader) return false;
  const cleaned = hostHeader.trim().toLowerCase();
  if (!cleaned) return false;
  if (cleaned.startsWith("[")) {
    const closeIdx = cleaned.indexOf("]");
    if (closeIdx === -1) return false;
    const host = cleaned.slice(1, closeIdx);
    const rest = cleaned.slice(closeIdx + 1);
    if (rest && (!rest.startsWith(":") || !/^\d+$/.test(rest.slice(1)))) {
      return false;
    }
    return LOOPBACK_HOSTS.has(host);
  }
  const parts = cleaned.split(":");
  if (parts.length > 2) return false;
  if (parts.length === 2 && !/^\d+$/.test(parts[1])) return false;
  return LOOPBACK_HOSTS.has(parts[0]);
}

/** Enforce same-origin Origin header on mutating BFF requests (CSRF defense). */
export function isSameOriginMutation(
  method: string,
  hostHeader: string | null,
  originHeader: string | null
): boolean {
  const upper = method.toUpperCase();
  if (upper === "GET" || upper === "HEAD") {
    return true;
  }
  if (!hostHeader || !isLoopbackHostHeader(hostHeader)) {
    return false;
  }
  if (!originHeader) {
    // Allow non-browser same-host local clients only when Host is valid loopback.
    return true;
  }
  try {
    const originUrl = new URL(originHeader);
    return (
      LOOPBACK_HOSTS.has(originUrl.hostname.toLowerCase()) &&
      originUrl.host.toLowerCase() === hostHeader.trim().toLowerCase()
    );
  } catch {
    return false;
  }
}

/** Allowlist only the frozen Milestone 9 (13) and Milestone 11 voice (5) FastAPI endpoints. */
export function checkAllowedBffRoute(
  method: string,
  rawSegments: readonly string[]
): RouteAllowlistResult {
  const upper = method.toUpperCase();
  const segments = rawSegments.map((s) => s.trim()).filter(Boolean);
  if (segments.length === 0 || segments.some((s) => s === "." || s === "..")) {
    return { allowed: false, statusCode: 404, reason: "Unknown API path." };
  }

  const [s0, s1, s2] = segments;
  const len = segments.length;

  let allowedMethods: readonly string[] | null = null;

  if (len === 1 && s0 === "health") {
    allowedMethods = ["GET"];
  } else if (len === 1 && s0 === "tasks") {
    allowedMethods = ["POST"];
  } else if (len === 2 && s0 === "tasks" && s1) {
    allowedMethods = ["GET"];
  } else if (len === 2 && s0 === "approvals" && s1 === "pending") {
    allowedMethods = ["GET"];
  } else if (len === 2 && s0 === "approvals" && s1 && s1 !== "pending") {
    allowedMethods = ["POST"];
  } else if (len === 3 && s0 === "sessions" && s1 && s2 === "emergency-stop") {
    allowedMethods = ["POST"];
  } else if (len === 2 && s0 === "sessions" && s1) {
    allowedMethods = ["GET", "DELETE"];
  } else if (len === 1 && s0 === "runs") {
    allowedMethods = ["GET"];
  } else if (len === 2 && s0 === "runs" && s1) {
    allowedMethods = ["GET", "DELETE"];
  } else if (len === 1 && s0 === "audit-events") {
    allowedMethods = ["GET"];
  } else if (len === 2 && s0 === "retention" && s1 === "purge") {
    allowedMethods = ["POST"];
  } else if (len === 2 && s0 === "voice" && s1 === "status") {
    allowedMethods = ["GET"];
  } else if (
    len === 2 &&
    s0 === "voice" &&
    (s1 === "consent" || s1 === "turns" || s1 === "stop" || s1 === "reset")
  ) {
    allowedMethods = ["POST"];
  }

  if (allowedMethods === null) {
    return { allowed: false, statusCode: 404, reason: "Endpoint is not allowlisted." };
  }
  if (!allowedMethods.includes(upper)) {
    return { allowed: false, statusCode: 405, reason: `Method ${upper} not allowed.` };
  }
  return { allowed: true, statusCode: 200, reason: "Allowed" };
}

/** Build upstream headers with server-side X-Jarvis-Token (never exposed to browser). */
export function buildUpstreamHeaders(
  apiToken: string | undefined,
  contentType: string | null
): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (contentType) {
    headers["Content-Type"] = contentType;
  }
  const trimmed = (apiToken ?? "").trim();
  if (trimmed) {
    headers["X-Jarvis-Token"] = trimmed;
  }
  return headers;
}
