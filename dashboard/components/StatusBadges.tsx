import React from "react";
import type {
  ExecutedTradeStatus,
  ProposalStatus,
  TradeSide,
} from "@/lib/types";

const PROPOSAL_STATUS_STYLES: Record<ProposalStatus, string> = {
  PENDING_APPROVAL:
    "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30",
  EXECUTING: "bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-500/30",
  APPROVED:
    "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30",
  REJECTED: "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30",
  EXPIRED: "bg-slate-500/15 text-slate-300 ring-1 ring-inset ring-slate-600/50",
  FAILED: "bg-rose-600/20 text-rose-300 ring-1 ring-inset ring-rose-500/40",
};

const TRADE_STATUS_STYLES: Record<ExecutedTradeStatus, string> = {
  OPEN: "bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-500/30",
  CLOSED:
    "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30",
  CANCELLED:
    "bg-slate-500/15 text-slate-300 ring-1 ring-inset ring-slate-600/50",
  FAILED: "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30",
};

export function SideBadge({ side }: { side: TradeSide }) {
  const isBuy = side === "BUY";
  return (
    <span
      className={`inline-flex items-center rounded-md px-2 py-0.5 text-xs font-bold tracking-wide ${
        isBuy
          ? "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/35"
          : "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/35"
      }`}
    >
      {side}
    </span>
  );
}

export function ProposalStatusBadge({ status }: { status: ProposalStatus }) {
  return (
    <span
      className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide ${
        PROPOSAL_STATUS_STYLES[status] ?? PROPOSAL_STATUS_STYLES.EXPIRED
      }`}
    >
      {status.replace("_", " ")}
    </span>
  );
}

export function TradeStatusBadge({ status }: { status: ExecutedTradeStatus }) {
  return (
    <span
      className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide ${
        TRADE_STATUS_STYLES[status] ?? TRADE_STATUS_STYLES.CANCELLED
      }`}
    >
      {status}
    </span>
  );
}

export function ModeBadge({ isPaper }: { isPaper: boolean }) {
  return (
    <span
      className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide ${
        isPaper
          ? "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30"
          : "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30"
      }`}
    >
      {isPaper ? "PAPER" : "LIVE"}
    </span>
  );
}
