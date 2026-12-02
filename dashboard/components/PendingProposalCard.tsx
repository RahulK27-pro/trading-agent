"use client";

import React, { useState } from "react";
import {
  CheckCircle2,
  XCircle,
  Clock,
  Loader2,
  AlertTriangle,
} from "lucide-react";
import { AgentReasoningAccordion } from "@/components/AgentReasoningAccordion";
import {
  SideBadge,
  StrategyBadge,
  TradeTypeBadge,
} from "@/components/StatusBadges";
import {
  computeTargetProfitStats,
  formatInr,
  formatIstTime,
  formatSignedInr,
  getErrorMessage,
  getRemainingSeconds,
  resolveEstimatedFees,
} from "@/lib/format";
import type { ProposalActionResponse, TradeProposalRow } from "@/lib/types";

const PROPOSAL_TTL_SECONDS = 60;

interface PendingProposalCardProps {
  proposal: TradeProposalRow;
  nowMs: number;
  onActionSuccess: (
    proposalId: string,
    result: ProposalActionResponse
  ) => void;
}

export function PendingProposalCard({
  proposal,
  nowMs,
  onActionSuccess,
}: PendingProposalCardProps) {
  const [submitting, setSubmitting] = useState<"approve" | "reject" | null>(
    null
  );
  const [error, setError] = useState<string | null>(null);

  const remainingSec = getRemainingSeconds(proposal.expires_at, nowMs);
  const progressPct = Math.min(
    100,
    Math.max(0, (remainingSec / PROPOSAL_TTL_SECONDS) * 100)
  );
  const isUrgent = remainingSec <= 15;
  const isExpired = remainingSec <= 0;

  const tradeType =
    proposal.trade_type ??
    proposal.agent_reasoning?.risk?.trade_type ??
    proposal.agent_reasoning?.scanner?.trade_type;
  const productType =
    proposal.product_type ?? proposal.agent_reasoning?.risk?.product_type;
  const strategyName =
    proposal.strategy_name ??
    proposal.agent_reasoning?.technical?.strategy_name ??
    proposal.agent_reasoning?.scanner?.strategy_name;
  const estimatedFees = resolveEstimatedFees(
    proposal.estimated_fees ?? proposal.agent_reasoning?.risk?.estimated_fees,
    tradeType,
    productType
  );
  const netRiskReward =
    proposal.net_risk_reward ??
    proposal.agent_reasoning?.risk?.net_risk_reward ??
    proposal.risk_reward;
  const resolvedProduct =
    productType ?? (tradeType === "SWING" ? "CNC" : "MIS");
  const targetStats = computeTargetProfitStats(
    proposal.side,
    Number(proposal.entry_price),
    Number(proposal.target_price),
    Number(proposal.quantity),
    estimatedFees
  );

  async function handleAction(action: "approve" | "reject") {
    setSubmitting(action);
    setError(null);

    try {
      const res = await fetch(`/api/proposals/${proposal.id}/${action}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body:
          action === "reject"
            ? JSON.stringify({ reason: "Manual user rejection via Dashboard" })
            : undefined,
      });

      const data = (await res.json()) as ProposalActionResponse;
      if (!res.ok) {
        setError(data.message || data.detail || `Request failed (${res.status})`);
        return;
      }

      onActionSuccess(proposal.id, data);
    } catch (err) {
      setError(getErrorMessage(err, `Failed to ${action} proposal`));
    } finally {
      setSubmitting(null);
    }
  }

  return (
    <article className="overflow-hidden rounded-xl border border-slate-800 bg-[#0f172a] shadow-lg shadow-black/30">
      {/* Top 60s Countdown Progress Bar */}
      <div className="h-1.5 w-full bg-slate-800/90">
        <div
          className={`h-full transition-all duration-500 ease-linear ${
            isUrgent ? "bg-rose-500" : "bg-emerald-400"
          }`}
          style={{ width: `${progressPct}%` }}
        />
      </div>

      <div className="space-y-4 p-4 sm:p-5">
        {/* Header: Symbol + Side + Timer */}
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-lg font-bold tracking-tight text-white">
                {proposal.symbol}
              </h3>
              <SideBadge side={proposal.side} />
              <TradeTypeBadge
                tradeType={tradeType}
                productType={productType}
              />
              <StrategyBadge strategy={strategyName} />
              <span className="rounded bg-slate-800 px-2 py-0.5 text-xs font-semibold text-slate-300 tabular-nums">
                Qty {proposal.quantity}
              </span>
            </div>
            <p className="text-xs text-slate-400">
              {proposal.groww_symbol || proposal.upstox_key || proposal.isin || "NSE"} •{" "}
              Proposed {formatIstTime(proposal.created_at)}
            </p>
          </div>

          <div
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-bold tabular-nums ${
              isUrgent
                ? "border-rose-500/40 bg-rose-500/15 text-rose-300"
                : "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
            }`}
          >
            <Clock className="h-3.5 w-3.5" />
            <span>{isExpired ? "Expiring..." : `${remainingSec}s left`}</span>
          </div>
        </div>

        {/* Key Price & Risk Metrics */}
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
          <div className="rounded-lg border border-slate-800/80 bg-[#070b14]/70 px-3 py-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              Entry
            </div>
            <div className="mt-0.5 text-sm font-bold text-white tabular-nums">
              {formatInr(proposal.entry_price)}
            </div>
          </div>

          <div className="rounded-lg border border-slate-800/80 bg-[#070b14]/70 px-3 py-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              Stop-Loss
            </div>
            <div className="mt-0.5 text-sm font-bold text-rose-400 tabular-nums">
              {formatInr(proposal.stop_loss)}
            </div>
          </div>

          <div className="rounded-lg border border-slate-800/80 bg-[#070b14]/70 px-3 py-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              Target
            </div>
            <div className="mt-0.5 flex flex-wrap items-baseline gap-1.5 text-sm font-bold text-emerald-400 tabular-nums">
              <span>{formatInr(proposal.target_price)}</span>
              {targetStats && (
                <span className="text-xs font-semibold text-emerald-300">
                  ({targetStats.targetMovePct >= 0 ? "+" : ""}
                  {targetStats.targetMovePct.toFixed(2)}%)
                </span>
              )}
            </div>
            {targetStats && (
              <div className="mt-0.5 text-[11px] font-medium text-emerald-300/80 tabular-nums">
                Net {formatSignedInr(targetStats.netProfit)} (
                {targetStats.netCapitalPct >= 0 ? "+" : ""}
                {targetStats.netCapitalPct.toFixed(2)}%)
              </div>
            )}
          </div>

          <div className="rounded-lg border border-slate-800/80 bg-[#070b14]/70 px-3 py-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              Net R:R
            </div>
            <div className="mt-0.5 text-sm font-bold text-sky-300 tabular-nums">
              1 : {Number(netRiskReward).toFixed(2)}
            </div>
          </div>

          <div className="rounded-lg border border-slate-800/80 bg-[#070b14]/70 px-3 py-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              Est. Fees ({resolvedProduct})
            </div>
            <div className="mt-0.5 text-sm font-bold text-amber-300 tabular-nums">
              {formatInr(estimatedFees)}
            </div>
          </div>

          <div className="rounded-lg border border-slate-800/80 bg-[#070b14]/70 px-3 py-2">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              Gross R:R
            </div>
            <div className="mt-0.5 text-sm font-bold text-slate-200 tabular-nums">
              1 : {Number(proposal.risk_reward).toFixed(2)}
            </div>
          </div>
        </div>

        {/* Expandable Agent Reasoning */}
        <AgentReasoningAccordion reasoning={proposal.agent_reasoning} />

        {/* Error Alert */}
        {error && (
          <div className="flex items-start gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
            <span>{error}</span>
          </div>
        )}

        {/* Action Buttons */}
        <div className="grid grid-cols-2 gap-3 pt-1">
          <button
            type="button"
            disabled={submitting !== null || isExpired}
            onClick={() => void handleAction("approve")}
            className="inline-flex items-center justify-center gap-2 rounded-lg bg-emerald-500 px-4 py-2.5 text-sm font-bold text-slate-950 transition hover:bg-emerald-400 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting === "approve" ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <CheckCircle2 className="h-4 w-4" />
            )}
            <span>
              {submitting === "approve" ? "Executing..." : "Approve & Execute"}
            </span>
          </button>

          <button
            type="button"
            disabled={submitting !== null || isExpired}
            onClick={() => void handleAction("reject")}
            className="inline-flex items-center justify-center gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-2.5 text-sm font-semibold text-rose-300 transition hover:bg-rose-500/20 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting === "reject" ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <XCircle className="h-4 w-4" />
            )}
            <span>{submitting === "reject" ? "Rejecting..." : "Reject"}</span>
          </button>
        </div>
      </div>
    </article>
  );
}
