import { NextRequest, NextResponse } from "next/server";

import {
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
    const rawBody = await request.text();
    if (rawBody) {
      init.body = rawBody;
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
