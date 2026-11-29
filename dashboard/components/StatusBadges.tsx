import React from "react";
import type {
  ExecutedTradeStatus,
  ProductType,
  ProposalStatus,
  TradeSide,
  TradeType,
  TradingMode,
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

const TRADING_MODE_STYLES: Record<TradingMode, string> = {
  ACTIVE:
    "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/35",
  LOCKED_DAILY:
    "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/35",
  PAUSED: "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/35",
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

export function TradeTypeBadge({
  tradeType,
  productType,
}: {
  tradeType?: TradeType | null;
  productType?: ProductType | null;
}) {
  const isSwing = tradeType === "SWING" || (!tradeType && productType === "CNC");
  const resolvedTradeType = tradeType ?? (isSwing ? "SWING" : "INTRADAY");
  const resolvedProductType = productType ?? (isSwing ? "CNC" : "MIS");

  return (
    <span
      className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide ${
        isSwing
          ? "bg-violet-500/15 text-violet-300 ring-1 ring-inset ring-violet-500/35"
          : "bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-500/35"
      }`}
    >
      {resolvedTradeType} · {resolvedProductType}
    </span>
  );
}

export function TradingModeBadge({ mode }: { mode: TradingMode }) {
  return (
    <span
      className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide ${
        TRADING_MODE_STYLES[mode] ?? TRADING_MODE_STYLES.PAUSED
      }`}
    >
      {mode === "LOCKED_DAILY" ? "LOCKED DAILY" : mode}
    </span>
  );
}

export function StrategyBadge({ strategy }: { strategy?: string | null }) {
  if (!strategy) return null;
  return (
    <span className="inline-flex items-center rounded-md bg-slate-800/90 px-2 py-0.5 text-[11px] font-medium text-slate-200 ring-1 ring-inset ring-slate-700">
      {strategy}
    </span>
  );
}

export function BreakevenBadge({ locked }: { locked?: boolean | null }) {
  if (!locked) return null;
  return (
    <span className="inline-flex items-center rounded-md bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-300 ring-1 ring-inset ring-emerald-500/30">
      BE Locked
    </span>
  );
}
