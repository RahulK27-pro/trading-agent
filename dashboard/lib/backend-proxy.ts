import { NextResponse } from "next/server";

/**
 * Resolves the FastAPI backend base URL from server-only or public env vars.
 */
export function getBackendBaseUrl(): string | null {
  const raw =
    process.env.BACKEND_API_URL || process.env.NEXT_PUBLIC_BACKEND_URL || "";
  const trimmed = raw.trim().replace(/\/+$/, "");
  if (!trimmed || trimmed.includes("your-vps-domain.com")) {
    return null;
  }
  return trimmed;
}

/**
 * Forwards a proposal approval or rejection POST request to the FastAPI backend
 * with the server-only Bearer token.
 */
export async function forwardProposalAction(
  proposalId: string,
  action: "approve" | "reject",
  bodyPayload: Record<string, unknown>
): Promise<NextResponse> {
  const baseUrl = getBackendBaseUrl();
  if (!baseUrl) {
    return NextResponse.json(
      {
        proposal_id: proposalId,
        status: "FAILED",
        message: "Backend URL is not configured on the server.",
      },
      { status: 503 }
    );
  }

  const token = (process.env.BACKEND_API_TOKEN || "").trim();
  const targetUrl = `${baseUrl}/api/proposals/${encodeURIComponent(proposalId)}/${action}`;

  try {
    const upstream = await fetch(targetUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify(bodyPayload),
      cache: "no-store",
      signal: AbortSignal.timeout(12000),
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
      {
        proposal_id: proposalId,
        status: "FAILED",
        message: `Backend unreachable: ${detail}`,
      },
      { status: 502 }
    );
  }
}
