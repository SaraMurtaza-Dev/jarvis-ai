import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { POST as proxyPost } from "@/app/api/jarvis/[...path]/route";
import { JarvisApiError, getHealth, listRuns } from "@/lib/api-client";
import {
  MAX_BFF_REQUEST_BODY_BYTES,
  buildUpstreamHeaders,
  checkAllowedBffRoute,
  isLoopbackHostHeader,
  isSameOriginMutation,
  resolveLoopbackBackendUrl,
} from "@/lib/proxy";

describe("BFF proxy security helpers", () => {
  it("accepts loopback backend URLs and rejects non-loopback targets", () => {
    expect(resolveLoopbackBackendUrl(undefined)).toBe("http://127.0.0.1:8765");
    expect(resolveLoopbackBackendUrl("http://localhost:8765/extra")).toBe(
      "http://localhost:8765"
    );
    expect(resolveLoopbackBackendUrl("http://[::1]:8765")).toBe("http://[::1]:8765");

    expect(() => resolveLoopbackBackendUrl("http://0.0.0.0:8765")).toThrow(
      /not loopback/i
    );
    expect(() => resolveLoopbackBackendUrl("https://evil.example.com")).toThrow(
      /not loopback/i
    );
    expect(() => resolveLoopbackBackendUrl("file:///etc/passwd")).toThrow(/http/i);
  });

  it("enforces loopback Host headers and same-origin CSRF checks on mutations", () => {
    expect(isLoopbackHostHeader("127.0.0.1:3000")).toBe(true);
    expect(isLoopbackHostHeader("localhost:3000")).toBe(true);
    expect(isLoopbackHostHeader("[::1]:3000")).toBe(true);
    expect(isLoopbackHostHeader("evil.example.com")).toBe(false);

    expect(
      isSameOriginMutation("POST", "127.0.0.1:3000", "http://127.0.0.1:3000")
    ).toBe(true);
    expect(
      isSameOriginMutation("POST", "127.0.0.1:3000", "https://evil.example.com")
    ).toBe(false);
    expect(
      isSameOriginMutation("DELETE", "127.0.0.1:3000", "http://localhost:9999")
    ).toBe(false);
  });

  it("allowlists only the 13 frozen Milestone 9 endpoints and HTTP methods", () => {
    expect(checkAllowedBffRoute("GET", ["health"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["health"])).toMatchObject({
      allowed: false,
      statusCode: 405,
    });
    expect(checkAllowedBffRoute("POST", ["tasks"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("GET", ["tasks", "t-1"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("GET", ["approvals", "pending"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["approvals", "appr-1"]).allowed).toBe(true);
    expect(
      checkAllowedBffRoute("POST", ["sessions", "s-1", "emergency-stop"]).allowed
    ).toBe(true);
    expect(checkAllowedBffRoute("GET", ["sessions", "s-1"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("DELETE", ["sessions", "s-1"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("GET", ["runs"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("GET", ["runs", "run-1"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("DELETE", ["runs", "run-1"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("GET", ["audit-events"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["retention", "purge"]).allowed).toBe(true);

    // Allowlist the 5 frozen Milestone 11 voice endpoints and exact HTTP methods
    expect(checkAllowedBffRoute("GET", ["voice", "status"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["voice", "status"])).toMatchObject({
      allowed: false,
      statusCode: 405,
    });
    expect(checkAllowedBffRoute("POST", ["voice", "consent"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["voice", "turns"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["voice", "stop"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("POST", ["voice", "reset"]).allowed).toBe(true);
    expect(checkAllowedBffRoute("GET", ["voice", "turns"])).toMatchObject({
      allowed: false,
      statusCode: 405,
    });
    expect(checkAllowedBffRoute("POST", ["voice", "unknown"])).toMatchObject({
      allowed: false,
      statusCode: 404,
    });
    expect(MAX_BFF_REQUEST_BODY_BYTES).toBe(2_700_000);

    // Reject unknown routes & path traversal
    expect(checkAllowedBffRoute("GET", ["admin", "secrets"])).toMatchObject({
      allowed: false,
      statusCode: 404,
    });
    expect(checkAllowedBffRoute("GET", ["..", "health"])).toMatchObject({
      allowed: false,
      statusCode: 404,
    });
  });

  it("attaches X-Jarvis-Token server-side without exposing empty tokens", () => {
    expect(buildUpstreamHeaders("secret-tok", "application/json")).toEqual({
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Jarvis-Token": "secret-tok",
    });
    expect(buildUpstreamHeaders("   ", null)).toEqual({
      Accept: "application/json",
    });
  });
});

describe("Typed API client contract handling", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("parses HealthResponse and forwards query parameters for listRuns", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            status: "ok",
            real_input_actions_enabled: false,
            autonomy_default: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ items: [], count: 0, limit: 10, offset: 0 }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );

    const health = await getHealth();
    expect(health).toEqual({
      status: "ok",
      real_input_actions_enabled: false,
      autonomy_default: 1,
    });

    const runs = await listRuns({ session_id: "sess-1", limit: 10, offset: 0 });
    expect(runs.count).toBe(0);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/jarvis/runs?session_id=sess-1&limit=10&offset=0",
      expect.objectContaining({ method: "GET" })
    );
  });

  it("maps structured ApiErrorResponse and 502 offline errors cleanly", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "UNAUTHORIZED",
            message: "Missing or invalid local API token.",
            detail: null,
          }),
          { status: 401, headers: { "Content-Type": "application/json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error_code: "BACKEND_UNREACHABLE",
            message: "Local JARVIS FastAPI backend is unreachable.",
            detail: null,
          }),
          { status: 502, headers: { "Content-Type": "application/json" } }
        )
      );

    await expect(listRuns()).rejects.toMatchObject({
      name: "JarvisApiError",
      status: 401,
      errorCode: "UNAUTHORIZED",
      isOffline: false,
    });

    try {
      await getHealth();
      expect.unreachable("Expected getHealth to throw JarvisApiError");
    } catch (err) {
      expect(err).toBeInstanceOf(JarvisApiError);
      expect((err as JarvisApiError).isOffline).toBe(true);
      expect((err as JarvisApiError).errorCode).toBe("BACKEND_UNREACHABLE");
    }
  });
});

describe("BFF proxy streaming body limit enforcement (413 PAYLOAD_TOO_LARGE)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  function makeChunkedRequest(
    chunks: Uint8Array[],
    headers: Record<string, string>,
    onCancel?: () => void,
    onPull?: (index: number) => void
  ): NextRequest {
    let idx = 0;
    const stream = new ReadableStream<Uint8Array>(
      {
        pull(controller) {
          if (idx >= chunks.length) {
            controller.close();
            return;
          }
          onPull?.(idx);
          controller.enqueue(chunks[idx]);
          idx += 1;
        },
        cancel() {
          onCancel?.();
        },
      },
      { highWaterMark: 0 }
    );

    const req = {
      method: "POST",
      headers: new Headers({
        host: "127.0.0.1:3000",
        origin: "http://127.0.0.1:3000",
        "content-type": "application/json",
        ...headers,
      }),
      nextUrl: new URL("http://127.0.0.1:3000/api/jarvis/voice/turns"),
      body: stream,
    } as unknown as NextRequest;
    return req;
  }

  it("rejects valid oversized Content-Length with 413 without reading the stream", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const pulled = vi.fn();
    const req = makeChunkedRequest(
      [new Uint8Array(100)],
      { "content-length": String(MAX_BFF_REQUEST_BODY_BYTES + 1) },
      undefined,
      pulled
    );

    const resp = await proxyPost(req, {
      params: Promise.resolve({ path: ["voice", "turns"] }),
    });
    expect(resp.status).toBe(413);
    const body = await resp.json();
    expect(body.error_code).toBe("PAYLOAD_TOO_LARGE");
    expect(pulled).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects missing Content-Length oversized stream with 413 and cancels reader", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const onCancel = vi.fn();
    const chunk = new Uint8Array(1_000_000).fill(65);
    const req = makeChunkedRequest([chunk, chunk, chunk, chunk], {}, onCancel);

    const resp = await proxyPost(req, {
      params: Promise.resolve({ path: ["voice", "turns"] }),
    });
    expect(resp.status).toBe(413);
    const body = await resp.json();
    expect(body.error_code).toBe("PAYLOAD_TOO_LARGE");
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects understated Content-Length multi-chunk stream as soon as byte limit is exceeded", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const onCancel = vi.fn();
    const pulledIndices: number[] = [];
    const chunk = new Uint8Array(1_000_000).fill(66);
    // 5 chunks of 1MB each; limit is 2.7MB so chunk #3 (index 2) pushes total to 3MB -> must stop & cancel before chunk #4/#5
    const req = makeChunkedRequest(
      [chunk, chunk, chunk, chunk, chunk],
      { "content-length": "100" },
      onCancel,
      (i) => pulledIndices.push(i)
    );

    const resp = await proxyPost(req, {
      params: Promise.resolve({ path: ["voice", "turns"] }),
    });
    expect(resp.status).toBe(413);
    const body = await resp.json();
    expect(body.error_code).toBe("PAYLOAD_TOO_LARGE");
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(pulledIndices).not.toContain(4);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});
