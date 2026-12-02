"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { AlertCircle, RefreshCw, Search } from "lucide-react";
import { AgentReasoningAccordion } from "@/components/AgentReasoningAccordion";
import {
  BreakevenBadge,
  ModeBadge,
  ProposalStatusBadge,
  SideBadge,
  StrategyBadge,
  TradeStatusBadge,
  TradeTypeBadge,
} from "@/components/StatusBadges";
import {
  computeNetRiskReward,
  computeTargetProfitStats,
  formatInr,
  formatIstDateTime,
  formatSignedInr,
  getErrorMessage,
  resolveEstimatedFees,
} from "@/lib/format";
import { getSupabaseClient } from "@/lib/supabase";
import type {
  ExecutedTradeRow,
  ExecutedTradeStatus,
  ProposalStatus,
  TradeProposalRow,
} from "@/lib/types";

type LogTab = "proposals" | "trades";
type PaperFilter = "ALL" | "PAPER" | "LIVE";

const PROPOSAL_STATUS_OPTIONS: Array<"ALL" | ProposalStatus> = [
  "ALL",
  "PENDING_APPROVAL",
  "EXECUTING",
  "APPROVED",
  "REJECTED",
  "EXPIRED",
  "FAILED",
];

const TRADE_STATUS_OPTIONS: Array<"ALL" | ExecutedTradeStatus> = [
  "ALL",
  "OPEN",
  "CLOSED",
  "CANCELLED",
  "FAILED",
];

export default function AuditLogsPage() {
  const supabase = useMemo(() => getSupabaseClient(), []);

  const [activeTab, setActiveTab] = useState<LogTab>("proposals");
  const [proposals, setProposals] = useState<TradeProposalRow[]>([]);
  const [trades, setTrades] = useState<ExecutedTradeRow[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const [symbolQuery, setSymbolQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<string>("ALL");
  const [paperFilter, setPaperFilter] = useState<PaperFilter>("ALL");

  const fetchLogs = useCallback(async () => {
    if (!supabase) {
      setLoading(false);
      return;
    }

    setLoading(true);
    setError(null);
    try {
      const [proposalsRes, tradesRes] = await Promise.all([
        supabase
          .from("trade_proposals")
          .select("*")
          .order("created_at", { ascending: false })
          .limit(100),
        supabase
          .from("executed_trades")
          .select("*")
          .order("executed_at", { ascending: false })
          .limit(100),
      ]);

      if (proposalsRes.error) throw proposalsRes.error;
      if (tradesRes.error) throw tradesRes.error;

      setProposals((proposalsRes.data ?? []) as TradeProposalRow[]);
      setTrades((tradesRes.data ?? []) as ExecutedTradeRow[]);
    } catch (err) {
      setError(getErrorMessage(err, "Failed to load audit logs"));
    } finally {
      setLoading(false);
    }
  }, [supabase]);

  useEffect(() => {
    void fetchLogs();
  }, [fetchLogs]);

  function handleTabChange(tab: LogTab) {
    setActiveTab(tab);
    setStatusFilter("ALL");
  }

  const filteredProposals = useMemo(() => {
    const q = symbolQuery.trim().toUpperCase();
    return proposals.filter((p) => {
      if (q && !p.symbol.toUpperCase().includes(q)) return false;
      if (statusFilter !== "ALL" && p.status !== statusFilter) return false;
      return true;
    });
  }, [proposals, symbolQuery, statusFilter]);

  const filteredTrades = useMemo(() => {
    const q = symbolQuery.trim().toUpperCase();
    return trades.filter((t) => {
      if (q && !t.symbol.toUpperCase().includes(q)) return false;
      if (statusFilter !== "ALL" && t.status !== statusFilter) return false;
      if (paperFilter === "PAPER" && !t.is_paper_trade) return false;
      if (paperFilter === "LIVE" && t.is_paper_trade) return false;
      return true;
    });
  }, [trades, symbolQuery, statusFilter, paperFilter]);

  const statusOptions =
    activeTab === "proposals" ? PROPOSAL_STATUS_OPTIONS : TRADE_STATUS_OPTIONS;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-white">Audit Logs</h1>
          <p className="mt-0.5 text-xs text-slate-400">
            Historical trade proposals, multi-agent reasoning snapshots, and
            executed order ledger.
          </p>
        </div>

        <button
          type="button"
          onClick={() => void fetchLogs()}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-[#0f172a] px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-700 hover:text-white"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          <span>Refresh</span>
        </button>
      </div>

      {error && (
        <div className="flex items-center gap-2.5 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
          <AlertCircle className="h-4 w-4 shrink-0 text-rose-400" />
          <span>{error}</span>
        </div>
      )}

      {/* Tabs + Filters Bar */}
      <div className="flex flex-col gap-3 rounded-xl border border-slate-800 bg-[#0f172a] p-4 lg:flex-row lg:items-center lg:justify-between">
        {/* Tabs */}
        <div className="inline-flex rounded-lg border border-slate-800 bg-[#070b14] p-1">
          <button
            type="button"
            onClick={() => handleTabChange("proposals")}
            className={`rounded-md px-3.5 py-1.5 text-xs font-semibold transition ${
              activeTab === "proposals"
                ? "bg-[#0f172a] text-emerald-400 ring-1 ring-inset ring-slate-700"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            Proposals ({proposals.length})
          </button>
          <button
            type="button"
            onClick={() => handleTabChange("trades")}
            className={`rounded-md px-3.5 py-1.5 text-xs font-semibold transition ${
              activeTab === "trades"
                ? "bg-[#0f172a] text-emerald-400 ring-1 ring-inset ring-slate-700"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            Executed Trades ({trades.length})
          </button>
        </div>

        {/* Filters */}
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="relative flex-1 sm:w-48 sm:flex-none">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-500" />
            <input
              type="text"
              value={symbolQuery}
              onChange={(e) => setSymbolQuery(e.target.value)}
              placeholder="Search symbol..."
              className="w-full rounded-lg border border-slate-700/80 bg-[#070b14] py-1.5 pl-8 pr-3 text-xs uppercase text-white placeholder-slate-500 focus:border-emerald-500 focus:outline-none"
            />
          </div>

          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            aria-label="Filter by status"
            className="rounded-lg border border-slate-700/80 bg-[#070b14] px-3 py-1.5 text-xs font-medium text-slate-200 focus:border-emerald-500 focus:outline-none"
          >
            {statusOptions.map((opt) => (
              <option key={opt} value={opt}>
                Status: {opt === "ALL" ? "All" : opt.replace("_", " ")}
              </option>
            ))}
          </select>

          {activeTab === "trades" && (
            <select
              value={paperFilter}
              onChange={(e) => setPaperFilter(e.target.value as PaperFilter)}
              aria-label="Filter by execution mode"
              className="rounded-lg border border-slate-700/80 bg-[#070b14] px-3 py-1.5 text-xs font-medium text-slate-200 focus:border-emerald-500 focus:outline-none"
            >
              <option value="ALL">Mode: All</option>
              <option value="PAPER">Mode: Paper</option>
              <option value="LIVE">Mode: Live</option>
            </select>
          )}
        </div>
      </div>

      {/* Content */}
      {loading ? (
        <div className="rounded-xl border border-slate-800 bg-[#0f172a] p-8 text-center text-sm text-slate-400">
          Loading audit history...
        </div>
      ) : activeTab === "proposals" ? (
        filteredProposals.length === 0 ? (
          <div className="rounded-xl border border-slate-800 bg-[#0f172a]/60 p-8 text-center text-sm text-slate-400">
            No matching trade proposals found.
          </div>
        ) : (
          <div className="space-y-3">
            {filteredProposals.map((proposal) => {
              const tradeType =
                proposal.trade_type ??
                proposal.agent_reasoning?.risk?.trade_type ??
                proposal.agent_reasoning?.scanner?.trade_type;
              const productType =
                proposal.product_type ??
                proposal.agent_reasoning?.risk?.product_type;
              const strategyName =
                proposal.strategy_name ??
                proposal.agent_reasoning?.technical?.strategy_name ??
                proposal.agent_reasoning?.scanner?.strategy_name;
              const estimatedFees = resolveEstimatedFees(
                proposal.estimated_fees ??
                  proposal.agent_reasoning?.risk?.estimated_fees,
                tradeType,
                productType
              );
              const netRiskReward =
                proposal.net_risk_reward ??
                proposal.agent_reasoning?.risk?.net_risk_reward ??
                proposal.risk_reward;
              const targetStats = computeTargetProfitStats(
                proposal.side,
                Number(proposal.entry_price),
                Number(proposal.target_price),
                Number(proposal.quantity),
                estimatedFees
              );

              return (
                <article
                  key={proposal.id}
                  className="space-y-3 rounded-xl border border-slate-800 bg-[#0f172a] p-4"
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-base font-bold text-white">
                          {proposal.symbol}
                        </span>
                        <SideBadge side={proposal.side} />
                        <TradeTypeBadge
                          tradeType={tradeType}
                          productType={productType}
                        />
                        <StrategyBadge strategy={strategyName} />
                        <ProposalStatusBadge status={proposal.status} />
                        {proposal.decided_via && (
                          <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] font-medium text-slate-300">
                            via {proposal.decided_via}
                          </span>
                        )}
                      </div>
                      <p className="text-xs text-slate-400 tabular-nums">
                        Created {formatIstDateTime(proposal.created_at)}
                        {proposal.decided_at &&
                          ` • Decided ${formatIstDateTime(proposal.decided_at)}`}
                      </p>
                    </div>

                    <div className="flex flex-wrap items-center gap-4 text-xs tabular-nums">
                      <div>
                        <span className="text-slate-400">Qty: </span>
                        <span className="font-semibold text-white">
                          {proposal.quantity}
                        </span>
                      </div>
                      <div>
                        <span className="text-slate-400">Entry: </span>
                        <span className="font-semibold text-white">
                          {formatInr(proposal.entry_price)}
                        </span>
                      </div>
                      <div>
                        <span className="text-slate-400">SL: </span>
                        <span className="font-semibold text-rose-400">
                          {formatInr(proposal.stop_loss)}
                        </span>
                      </div>
                      <div>
                        <span className="text-slate-400">TGT: </span>
                        <span className="font-semibold text-emerald-400">
                          {formatInr(proposal.target_price)}
                          {targetStats && (
                            <span className="ml-1 text-emerald-300/90">
                              ({targetStats.targetMovePct >= 0 ? "+" : ""}
                              {targetStats.targetMovePct.toFixed(2)}%
                              {targetStats.netCapitalPct !== 0
                                ? ` · Net ${targetStats.netCapitalPct >= 0 ? "+" : ""}${targetStats.netCapitalPct.toFixed(2)}%`
                                : ""}
                              )
                            </span>
                          )}
                        </span>
                      </div>
                      <div>
                        <span className="text-slate-400">Net R:R </span>
                        <span className="font-semibold text-sky-300">
                          1:{Number(netRiskReward).toFixed(2)}
                        </span>
                      </div>
                      <div>
                        <span className="text-slate-400">Fees: </span>
                        <span className="font-semibold text-amber-300">
                          {formatInr(estimatedFees)}
                        </span>
                      </div>
                    </div>
                  </div>

                  {proposal.rejection_reason && (
                    <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
                      <span className="font-semibold">Reason: </span>
                      {proposal.rejection_reason}
                    </div>
                  )}

                  <AgentReasoningAccordion reasoning={proposal.agent_reasoning} />
                </article>
              );
            })}
          </div>
        )
      ) : filteredTrades.length === 0 ? (
        <div className="rounded-xl border border-slate-800 bg-[#0f172a]/60 p-8 text-center text-sm text-slate-400">
          No matching executed trades found.
        </div>
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#0f172a]">
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-sm">
              <thead>
                <tr className="border-b border-slate-800 bg-[#070b14]/60 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                  <th className="px-4 py-3">Symbol / Strategy</th>
                  <th className="px-4 py-3">Side / Qty</th>
                  <th className="px-4 py-3">Entry / Exit</th>
                  <th className="px-4 py-3">SL / TGT / Net R:R</th>
                  <th className="px-4 py-3">Mode / Fees</th>
                  <th className="px-4 py-3">Status / Exit Reason</th>
                  <th className="px-4 py-3 text-right">PnL</th>
                  <th className="px-4 py-3 text-right">Timestamp</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80">
                {filteredTrades.map((trade) => {
                  const pnlNum = Number(trade.pnl || 0);
                  const estimatedFees = resolveEstimatedFees(
                    trade.estimated_fees,
                    trade.trade_type,
                    trade.product_type
                  );
                  const netRiskReward = computeNetRiskReward(
                    Number(trade.entry_price),
                    Number(trade.stop_loss),
                    Number(trade.target_price),
                    Number(trade.quantity),
                    estimatedFees
                  );
                  return (
                    <tr
                      key={trade.id}
                      className="transition hover:bg-[#162036]/60"
                    >
                      <td className="px-4 py-3">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-semibold text-white">
                            {trade.symbol}
                          </span>
                          <TradeTypeBadge
                            tradeType={trade.trade_type}
                            productType={trade.product_type}
                          />
                          <StrategyBadge strategy={trade.strategy_name} />
                          <BreakevenBadge locked={trade.breakeven_locked} />
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-slate-500">
                          {trade.groww_order_id || "—"}
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex items-center gap-2">
                          <SideBadge side={trade.side} />
                          <span className="font-medium text-slate-300 tabular-nums">
                            x{trade.quantity}
                          </span>
                        </div>
                      </td>
                      <td className="px-4 py-3 text-xs tabular-nums">
                        <div className="font-semibold text-slate-200">
                          {formatInr(trade.entry_price)}
                        </div>
                        <div className="text-slate-400">
                          Exit:{" "}
                          {trade.exit_price !== null
                            ? formatInr(trade.exit_price)
                            : "—"}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-xs tabular-nums">
                        <div className="text-rose-400">
                          SL: {formatInr(trade.stop_loss)}
                        </div>
                        <div className="text-emerald-400">
                          TGT: {formatInr(trade.target_price)}
                        </div>
                        {netRiskReward !== null && (
                          <div className="text-sky-300">
                            Net R:R 1:{netRiskReward.toFixed(2)}
                          </div>
                        )}
                      </td>
                      <td className="px-4 py-3 text-xs tabular-nums">
                        <ModeBadge isPaper={trade.is_paper_trade} />
                        <div className="mt-1 text-amber-300">
                          Fees: {formatInr(estimatedFees)}
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        <TradeStatusBadge status={trade.status} />
                        {trade.exit_reason && (
                          <div className="mt-1 max-w-[180px] text-[11px] text-slate-300">
                            {trade.exit_reason}
                          </div>
                        )}
                      </td>
                      <td
                        className={`px-4 py-3 text-right font-bold tabular-nums ${
                          pnlNum > 0
                            ? "text-emerald-400"
                            : pnlNum < 0
                            ? "text-rose-400"
                            : "text-slate-300"
                        }`}
                      >
                        {formatSignedInr(pnlNum)}
                      </td>
                      <td className="px-4 py-3 text-right text-xs text-slate-400 tabular-nums">
                        {formatIstDateTime(trade.executed_at)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
