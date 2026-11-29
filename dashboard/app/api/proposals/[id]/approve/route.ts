import type { NextRequest } from "next/server";
import { forwardProposalAction } from "@/lib/backend-proxy";

export const dynamic = "force-dynamic";

export async function POST(
  _req: NextRequest,
  context: { params: Promise<{ id: string }> }
) {
  const { id } = await context.params;
  return forwardProposalAction(id, "approve", { decided_via: "DASHBOARD" });
}
