import { NextResponse } from "next/server";
import { getBackendBaseUrl } from "@/lib/backend-proxy";

export const dynamic = "force-dynamic";

/**
 * Proxies a 1-click Nifty 200 watchlist sync request to the FastAPI backend
 * using the server-only Bearer token.
 */
export async function POST(): Promise<NextResponse> {
  const token = (process.env.BACKEND_API_TOKEN || "").trim();
  if (!token) {
    return NextResponse.json(
      { message: "BACKEND_API_TOKEN is not configured on the server." },
      { status: 500 }
    );
  }

  const backendUrl = getBackendBaseUrl();
  if (!backendUrl) {
    return NextResponse.json(
      { message: "Backend URL is not configured on the server." },
      { status: 503 }
    );
  }

  const targetUrl = `${backendUrl}/api/watchlist/sync-nifty200`;

  try {
    const upstream = await fetch(targetUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      cache: "no-store",
      signal: AbortSignal.timeout(45000),
    });

    const text = await upstream.text();
    let parsed: Record<string, unknown>;
    try {
      parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
    } catch {
      parsed = { message: text || upstream.statusText };
    }

    if (!upstream.ok && !parsed.message && typeof parsed.detail === "string") {
      parsed.message = parsed.detail;
    }

    return NextResponse.json(parsed, { status: upstream.status });
  } catch (error) {
    const detail =
      error instanceof Error ? error.message : "Failed to reach trading backend";
    return NextResponse.json(
      { message: `Backend unreachable: ${detail}` },
      { status: 502 }
    );
  }
}
