import { NextResponse } from "next/server";
import { getBackendBaseUrl } from "@/lib/backend-proxy";
import type { BackendHealth } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET() {
  const baseUrl = getBackendBaseUrl();
  if (!baseUrl) {
    const unconfigured: BackendHealth = {
      ok: false,
      offline: true,
      error: "Backend URL not configured",
    };
    return NextResponse.json(unconfigured, { status: 200 });
  }

  try {
    const upstream = await fetch(`${baseUrl}/api/health`, {
      method: "GET",
      cache: "no-store",
      signal: AbortSignal.timeout(4500),
    });

    if (!upstream.ok) {
      const degraded: BackendHealth = {
        ok: false,
        offline: true,
        error: `HTTP ${upstream.status}`,
      };
      return NextResponse.json(degraded, { status: 200 });
    }

    const data = (await upstream.json()) as BackendHealth;
    return NextResponse.json(
      {
        ...data,
        ok: true,
        offline: false,
      } satisfies BackendHealth,
      { status: 200 }
    );
  } catch {
    const offline: BackendHealth = {
      ok: false,
      offline: true,
      error: "VPS unreachable",
    };
    return NextResponse.json(offline, { status: 200 });
  }
}
