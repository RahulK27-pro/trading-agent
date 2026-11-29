"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertCircle,
  CheckCircle2,
  IndianRupee,
  Layers,
  Radio,
  RefreshCw,
  ShieldAlert,
  TrendingUp,
} from "lucide-react";
import { useBackendHealth } from "@/components/HealthProvider";
import { PendingProposalCard } from "@/components/PendingProposalCard";
import {
  ModeBadge,
  SideBadge,
  TradeStatusBadge,
} from "@/components/StatusBadges";
import {
  formatInr,
  formatIstTime,
  formatSignedInr,
  getErrorMessage,
  getIstTodayStartIso,
} from "@/lib/format";
import { getSupabaseClient } from "@/lib/supabase";
import type {
  ExecutedTradeRow,
  ProposalActionResponse,
  TradeProposalRow,
} from "@/lib/types";

function upsertById<T extends { id: string }>(
  items: T[],
  incoming: T,
  sortFn: (a: T, b: T) => number
): T[] {
  const next = items.filter((item) => item.id !== incoming.id);
  next.push(incoming);
  next.sort(sortFn);
  return next;
}

export default function DashboardPage() {
  const { health, refreshHealth } = useBackendHealth();

  const [proposals, setProposals] = useState<TradeProposalRow[]>([]);
  const [trades, setTrades] = useState<ExecutedTradeRow[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [actionBanner, setActionBanner] = useState<string | null>(null);
  const [realtimeStatus, setRealtimeStatus] = useState<string>("CONNECTING");
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const supabase = useMemo(() => getSupabaseClient(), []);

  const loadInitialData = useCallback(async () => {
    if (!supabase) {
      setLoading(false);
      return;
    }

    setLoading(true);
    setError(null);
    try {
      const todayIso = getIstTodayStartIso();

      const [proposalsRes, tradesRes] = await Promise.all([
        supabase
          .from("trade_proposals")
          .select("*")
          .eq("status", "PENDING_APPROVAL")
          .order("created_at", { ascending: false })
          .limit(20),
        supabase
          .from("executed_trades")
          .select("*")
          .or(`status.eq.OPEN,executed_at.gte.${todayIso}`)
          .order("executed_at", { ascending: false })
          .limit(50),
      ]);

      if (proposalsRes.error) throw proposalsRes.error;
      if (tradesRes.error) throw tradesRes.error;

      setProposals((proposalsRes.data ?? []) as TradeProposalRow[]);
      setTrades((tradesRes.data ?? []) as ExecutedTradeRow[]);
    } catch (err) {
      setError(getErrorMessage(err, "Failed to load dashboard data"));
    } finally {
      setLoading(false);
    }
  }, [supabase]);

  // 1-second ticker for live 60-second countdown timers
  useEffect(() => {
    const timer = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(timer);
  }, []);

  // Initial fetch + Supabase Realtime subscriptions
  useEffect(() => {
    void loadInitialData();

    if (!supabase) {
      setRealtimeStatus("UNCONFIGURED");
      return;
    }

    const channel = supabase
      .channel("dashboard-realtime")
      .on(
        "postgres_changes",
        { event: "*", schema: "public", table: "trade_proposals" },
        (payload) => {
          if (payload.eventType === "DELETE") {
            const deletedId = (payload.old as { id?: string })?.id;
            if (deletedId) {
              setProposals((prev) => prev.filter((p) => p.id !== deletedId));
            }
            return;
          }

          const row = payload.new as TradeProposalRow;
          if (!row?.id) return;

          if (row.status === "PENDING_APPROVAL") {
            setProposals((prev) =>
              upsertById(
                prev,
                row,
                (a, b) =>
                  new Date(b.created_at).getTime() -
                  new Date(a.created_at).getTime()
              )
            );
          } else {
            setProposals((prev) => prev.filter((p) => p.id !== row.id));
          }
        }
      )
      .on(
        "postgres_changes",
        { event: "*", schema: "public", table: "executed_trades" },
        (payload) => {
          if (payload.eventType === "DELETE") {
            const deletedId = (payload.old as { id?: string })?.id;
            if (deletedId) {
              setTrades((prev) => prev.filter((t) => t.id !== deletedId));
            }
            return;
          }

          const row = payload.new as ExecutedTradeRow;
          if (!row?.id) return;

          setTrades((prev) =>
            upsertById(
              prev,
              row,
              (a, b) =>
                new Date(b.executed_at).getTime() -
                new Date(a.executed_at).getTime()
            )
          );
        }
      )
      .subscribe((status) => {
        setRealtimeStatus(status);
      });

    return () => {
      void supabase.removeChannel(channel);
    };
  }, [supabase, loadInitialData]);

  const activePendingProposals = useMemo(() => {
    return proposals.filter((p) => {
      if (p.status !== "PENDING_APPROVAL") return false;
      const expiryMs = new Date(p.expires_at).getTime();
      // Keep visible up to 5 seconds past expiry while backend marks EXPIRED
      return Number.isNaN(expiryMs) || expiryMs + 5000 > nowMs;
    });
  }, [proposals, nowMs]);

  const openPositionsCount = useMemo(
    () => trades.filter((t) => t.status === "OPEN").length,
    [trades]
  );

  const todayRealizedPnl = useMemo(() => {
    const todayStartMs = new Date(getIstTodayStartIso()).getTime();
    return trades.reduce((sum, trade) => {
      const execMs = new Date(trade.executed_at).getTime();
      if (trade.status === "CLOSED" && execMs >= todayStartMs) {
        return sum + Number(trade.pnl || 0);
      }
      return sum;
    }, 0);
  }, [trades]);

  function handleProposalActionSuccess(
    proposalId: string,
    result: ProposalActionResponse
  ) {
    setProposals((prev) => prev.filter((p) => p.id !== proposalId));
    setActionBanner(
      result.message || `Proposal ${result.status.toLowerCase()}`
    );
    void loadInitialData();
    void refreshHealth();
  }

  return (
    <div className="space-y-6">
      {/* Unconfigured Supabase Notice */}
      {!supabase && (
        <div className="flex items-start gap-3 rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 text-sm text-amber-200">
          <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-amber-400" />
          <div>
            <p className="font-semibold">Supabase environment not configured</p>
            <p className="mt-1 text-xs text-amber-200/80">
              Set <code className="rounded bg-black/30 px-1 py-0.5">NEXT_PUBLIC_SUPABASE_URL</code>{" "}
              and{" "}
              <code className="rounded bg-black/30 px-1 py-0.5">NEXT_PUBLIC_SUPABASE_ANON_KEY</code>{" "}
              in <code className="rounded bg-black/30 px-1 py-0.5">.env.local</code> or Vercel
              Project Settings to enable Realtime trade streaming.
            </p>
          </div>
        </div>
      )}

      {/* Action Feedback Banner */}
      {actionBanner && (
        <div className="flex items-center justify-between gap-3 rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-200">
          <div className="flex items-center gap-2.5">
            <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-400" />
            <span>{actionBanner}</span>
          </div>
          <button
            type="button"
            onClick={() => setActionBanner(null)}
            className="text-xs font-medium text-emerald-300 hover:text-white"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Error Banner */}
      {error && (
        <div className="flex items-center justify-between gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
          <div className="flex items-center gap-2.5">
            <AlertCircle className="h-4 w-4 shrink-0 text-rose-400" />
            <span>{error}</span>
          </div>
          <button
            type="button"
            onClick={() => void loadInitialData()}
            className="text-xs font-semibold text-rose-300 underline hover:text-white"
          >
            Retry
          </button>
        </div>
      )}

      {/* Top Summary Strip */}
      <section
        aria-label="Trading Summary"
        className="grid grid-cols-2 gap-3 lg:grid-cols-4"
      >
        {/* Today's Realized PnL */}
        <div className="rounded-xl border border-slate-800 bg-[#0f172a] p-4">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>Today&apos;s Realized PnL</span>
            <IndianRupee className="h-4 w-4 text-slate-500" />
          </div>
          <div
            className={`mt-2 text-xl font-bold tabular-nums sm:text-2xl ${
              todayRealizedPnl > 0
                ? "text-emerald-400"
                : todayRealizedPnl < 0
                ? "text-rose-400"
                : "text-white"
            }`}
          >
            {formatSignedInr(todayRealizedPnl)}
          </div>
          <p className="mt-1 text-[11px] text-slate-500">Closed trades today (IST)</p>
        </div>

        {/* Open Positions */}
        <div className="rounded-xl border border-slate-800 bg-[#0f172a] p-4">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>Open Positions</span>
            <Layers className="h-4 w-4 text-sky-400" />
          </div>
          <div className="mt-2 text-xl font-bold text-white tabular-nums sm:text-2xl">
            {openPositionsCount}
          </div>
          <p className="mt-1 text-[11px] text-slate-500">Active intraday legs</p>
        </div>

        {/* Pending Proposals */}
        <div className="rounded-xl border border-slate-800 bg-[#0f172a] p-4">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>Pending Approvals</span>
            <Activity
              className={`h-4 w-4 ${
                activePendingProposals.length > 0
                  ? "animate-pulse text-amber-400"
                  : "text-slate-500"
              }`}
            />
          </div>
          <div className="mt-2 text-xl font-bold text-white tabular-nums sm:text-2xl">
            {activePendingProposals.length}
          </div>
          <p className="mt-1 text-[11px] text-slate-500">60s execution window</p>
        </div>

        {/* Backend Connection / Mode */}
        <div className="rounded-xl border border-slate-800 bg-[#0f172a] p-4">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>Engine &amp; Feed</span>
            <Radio
              className={`h-4 w-4 ${
                health.ok && health.websocket_connected
                  ? "text-emerald-400"
                  : health.ok
                  ? "text-amber-400"
                  : "text-rose-400"
              }`}
            />
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {health.offline || !health.ok ? (
              <span className="text-base font-bold text-rose-400">Offline</span>
            ) : (
              <>
                <ModeBadge isPaper={health.paper_trading !== false} />
                <span className="text-sm font-semibold text-slate-200">
                  {health.websocket_connected ? "WS Live" : "WS Idle"}
                </span>
              </>
            )}
          </div>
          <p className="mt-1.5 text-[11px] text-slate-500">
            Realtime:{" "}
            <span
              className={
                realtimeStatus === "SUBSCRIBED"
                  ? "text-emerald-400"
                  : "text-slate-400"
              }
            >
              {realtimeStatus}
            </span>
          </p>
        </div>
      </section>

      {/* Pending Proposals Queue */}
      <section aria-label="Pending Trade Proposals" className="space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <h1 className="text-base font-bold text-white sm:text-lg">
              Pending Trade Proposals
            </h1>
            {activePendingProposals.length > 0 && (
              <span className="rounded-full bg-amber-500/15 px-2.5 py-0.5 text-xs font-bold text-amber-300 tabular-nums">
                {activePendingProposals.length}
              </span>
            )}
          </div>
          <button
            type="button"
            onClick={() => void loadInitialData()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-[#0f172a] px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-700 hover:text-white"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            <span>Sync</span>
          </button>
        </div>

        {loading ? (
          <div className="rounded-xl border border-slate-800 bg-[#0f172a] p-8 text-center text-sm text-slate-400">
            Loading live trade proposals...
          </div>
        ) : activePendingProposals.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-800 bg-[#0f172a]/50 p-8 text-center">
            <TrendingUp className="mx-auto h-7 w-7 text-slate-600" />
            <p className="mt-2 text-sm font-medium text-slate-300">
              No pending proposals right now
            </p>
            <p className="mt-1 text-xs text-slate-500">
              Quant scanner triggers validated by Gemini AI &amp; Risk Manager
              will appear here instantly via Supabase Realtime.
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {activePendingProposals.map((proposal) => (
              <PendingProposalCard
                key={proposal.id}
                proposal={proposal}
                nowMs={nowMs}
                onActionSuccess={handleProposalActionSuccess}
              />
            ))}
          </div>
        )}
      </section>

      {/* Today's Open & Recent Executed Trades */}
      <section aria-label="Executed Trades" className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-bold text-white sm:text-lg">
            Open &amp; Today&apos;s Executed Trades
          </h2>
          <span className="text-xs text-slate-400 tabular-nums">
            {trades.length} {trades.length === 1 ? "trade" : "trades"}
          </span>
        </div>

        {trades.length === 0 ? (
          <div className="rounded-xl border border-slate-800 bg-[#0f172a]/60 p-8 text-center text-sm text-slate-400">
            No trades executed today yet.
          </div>
        ) : (
          <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#0f172a]">
            {/* Desktop Table */}
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full border-collapse text-left text-sm">
                <thead>
                  <tr className="border-b border-slate-800 bg-[#070b14]/60 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                    <th className="px-4 py-3">Symbol</th>
                    <th className="px-4 py-3">Side / Qty</th>
                    <th className="px-4 py-3">Entry</th>
                    <th className="px-4 py-3">SL / Target</th>
                    <th className="px-4 py-3">Mode</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3 text-right">PnL</th>
                    <th className="px-4 py-3 text-right">Executed</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80">
                  {trades.map((trade) => {
                    const pnlNum = Number(trade.pnl || 0);
                    return (
                      <tr
                        key={trade.id}
                        className="transition hover:bg-[#162036]/60"
                      >
                        <td className="px-4 py-3">
                          <div className="font-semibold text-white">
                            {trade.symbol}
                          </div>
                          <div className="font-mono text-[11px] text-slate-500">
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
                        <td className="px-4 py-3 font-medium text-slate-200 tabular-nums">
                          {formatInr(trade.entry_price)}
                          {trade.exit_price !== null && (
                            <div className="text-[11px] text-slate-400">
                              Exit: {formatInr(trade.exit_price)}
                            </div>
                          )}
                        </td>
                        <td className="px-4 py-3 text-xs tabular-nums">
                          <div className="text-rose-400">
                            SL: {formatInr(trade.stop_loss)}
                          </div>
                          <div className="text-emerald-400">
                            TGT: {formatInr(trade.target_price)}
                          </div>
                        </td>
                        <td className="px-4 py-3">
                          <ModeBadge isPaper={trade.is_paper_trade} />
                        </td>
                        <td className="px-4 py-3">
                          <TradeStatusBadge status={trade.status} />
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
                          {formatIstTime(trade.executed_at)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile Cards */}
            <div className="divide-y divide-slate-800/80 md:hidden">
              {trades.map((trade) => {
                const pnlNum = Number(trade.pnl || 0);
                return (
                  <div key={trade.id} className="space-y-2 p-4">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-2">
                        <span className="font-bold text-white">
                          {trade.symbol}
                        </span>
                        <SideBadge side={trade.side} />
                        <span className="text-xs text-slate-400 tabular-nums">
                          x{trade.quantity}
                        </span>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <ModeBadge isPaper={trade.is_paper_trade} />
                        <TradeStatusBadge status={trade.status} />
                      </div>
                    </div>

                    <div className="flex items-center justify-between text-xs tabular-nums">
                      <span className="text-slate-400">
                        Entry:{" "}
                        <span className="font-semibold text-slate-200">
                          {formatInr(trade.entry_price)}
                        </span>
                      </span>
                      <span
                        className={`font-bold ${
                          pnlNum > 0
                            ? "text-emerald-400"
                            : pnlNum < 0
                            ? "text-rose-400"
                            : "text-slate-300"
                        }`}
                      >
                        {formatSignedInr(pnlNum)}
                      </span>
                    </div>

                    <div className="flex items-center justify-between text-[11px] text-slate-500 tabular-nums">
                      <span>
                        SL {formatInr(trade.stop_loss)} • TGT{" "}
                        {formatInr(trade.target_price)}
                      </span>
                      <span>{formatIstTime(trade.executed_at)}</span>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
