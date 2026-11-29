import type { NextRequest } from "next/server";
import { forwardProposalAction } from "@/lib/backend-proxy";

export const dynamic = "force-dynamic";

export async function POST(
  req: NextRequest,
  context: { params: Promise<{ id: string }> }
) {
  const { id } = await context.params;

  let reason: string | undefined;
  try {
    const body = (await req.json()) as { reason?: unknown };
    if (typeof body?.reason === "string" && body.reason.trim()) {
      reason = body.reason.trim();
    }
  } catch {
    // Optional body omitted
  }

  return forwardProposalAction(id, "reject", {
    decided_via: "DASHBOARD",
    ...(reason ? { reason } : {}),
  });
}
