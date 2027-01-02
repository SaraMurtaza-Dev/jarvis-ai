import { NextRequest, NextResponse } from "next/server";

import {
  MAX_BFF_REQUEST_BODY_BYTES,
  buildUpstreamHeaders,
  checkAllowedBffRoute,
  isLoopbackHostHeader,
  isSameOriginMutation,
  resolveLoopbackBackendUrl,
} from "@/lib/proxy";

export const dynamic = "force-dynamic";

function jsonError(status: number, errorCode: string, message: string): NextResponse {
  return NextResponse.json(
    { error_code: errorCode, message, detail: null },
    { status, headers: { "Cache-Control": "no-store" } }
  );
}

type BoundedBodyReadResult =
  | { readonly ok: true; readonly body: string }
  | {
      readonly ok: false;
      readonly status: number;
      readonly errorCode: string;
      readonly message: string;
    };

async function readBoundedRequestBody(
  request: NextRequest,
  maxBytes: number
): Promise<BoundedBodyReadResult> {
  const contentLengthHeader = request.headers.get("content-length");
  if (contentLengthHeader) {
    const declaredLength = Number(contentLengthHeader);
    if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
      return {
        ok: false,
        status: 413,
        errorCode: "PAYLOAD_TOO_LARGE",
        message: `Request body exceeds maximum allowed size (${maxBytes} bytes).`,
      };
    }
  }

  if (!request.body) {
    return { ok: true, body: "" };
  }

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      if (value && value.byteLength > 0) {
        totalBytes += value.byteLength;
        if (totalBytes > maxBytes) {
          try {
            await reader.cancel("Request body exceeds maximum allowed size.");
          } catch {
            // Best-effort cancellation on oversized stream.
          }
          return {
            ok: false,
            status: 413,
            errorCode: "PAYLOAD_TOO_LARGE",
            message: `Request body exceeds maximum allowed size (${maxBytes} bytes).`,
          };
        }
        chunks.push(value);
      }
    }
  } catch {
    try {
      await reader.cancel("Failed to read request body stream.");
    } catch {
      // Ignore secondary cancel error.
    }
    return {
      ok: false,
      status: 400,
      errorCode: "INVALID_REQUEST_BODY",
      message: "Failed to read request body stream.",
    };
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // Reader lock may already be released after cancel.
    }
  }

  if (totalBytes === 0) {
    return { ok: true, body: "" };
  }

  const merged = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { ok: true, body: new TextDecoder().decode(merged) };
}

async function handleProxy(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
): Promise<NextResponse> {
  const hostHeader = request.headers.get("host");
  if (!isLoopbackHostHeader(hostHeader)) {
    return jsonError(400, "INVALID_HOST", "Non-loopback Host header rejected.");
  }

  const originHeader = request.headers.get("origin");
  if (!isSameOriginMutation(request.method, hostHeader, originHeader)) {
    return jsonError(403, "CROSS_ORIGIN_FORBIDDEN", "Cross-origin mutation rejected.");
  }

  const { path } = await context.params;
  const routeCheck = checkAllowedBffRoute(request.method, path);
  if (!routeCheck.allowed) {
    return jsonError(
      routeCheck.statusCode,
      routeCheck.statusCode === 405 ? "METHOD_NOT_ALLOWED" : "NOT_FOUND",
      routeCheck.reason
    );
  }

  let backendOrigin: string;
  try {
    backendOrigin = resolveLoopbackBackendUrl(process.env.JARVIS_API_BASE_URL);
  } catch {
    return jsonError(
      500,
      "INVALID_BACKEND_CONFIG",
      "Configured JARVIS_API_BASE_URL is invalid or non-loopback."
    );
  }

  const encodedPath = path.map((seg) => encodeURIComponent(seg)).join("/");
  const search = request.nextUrl.search || "";
  const upstreamUrl = `${backendOrigin}/api/v1/${encodedPath}${search}`;
  const upstreamHeaders = buildUpstreamHeaders(
    process.env.JARVIS_API_TOKEN,
    request.headers.get("content-type")
  );

  const init: RequestInit = {
    method: request.method,
    headers: upstreamHeaders,
    cache: "no-store",
  };
  if (request.method === "POST") {
    const bodyResult = await readBoundedRequestBody(request, MAX_BFF_REQUEST_BODY_BYTES);
    if (!bodyResult.ok) {
      return jsonError(bodyResult.status, bodyResult.errorCode, bodyResult.message);
    }
    if (bodyResult.body) {
      init.body = bodyResult.body;
    }
  }

  try {
    const upstreamResp = await fetch(upstreamUrl, init);
    const responseText = await upstreamResp.text();
    const contentType = upstreamResp.headers.get("content-type") || "application/json";

    return new NextResponse(responseText, {
      status: upstreamResp.status,
      headers: {
        "Content-Type": contentType,
        "Cache-Control": "no-store",
      },
    });
  } catch {
    return jsonError(
      502,
      "BACKEND_UNREACHABLE",
      "Local JARVIS FastAPI backend is unreachable on loopback."
    );
  }
}

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
): Promise<NextResponse> {
  return handleProxy(request, context);
}

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
): Promise<NextResponse> {
  return handleProxy(request, context);
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
): Promise<NextResponse> {
  return handleProxy(request, context);
}
