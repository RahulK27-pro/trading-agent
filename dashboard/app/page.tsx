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
  ShieldCheck,
  TrendingUp,
} from "lucide-react";
import { useBackendHealth } from "@/components/HealthProvider";
import { PendingProposalCard } from "@/components/PendingProposalCard";
import { ScannerRadarSection } from "@/components/ScannerRadarSection";
import {
  BreakevenBadge,
  ModeBadge,
  SideBadge,
  StrategyBadge,
  TradeStatusBadge,
  TradeTypeBadge,
  TradingModeBadge,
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
  RadarResponse,
  SystemStateRow,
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
  const [systemState, setSystemState] = useState<SystemStateRow | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [actionBanner, setActionBanner] = useState<string | null>(null);
  const [realtimeStatus, setRealtimeStatus] = useState<string>("CONNECTING");
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [radar, setRadar] = useState<RadarResponse | null>(null);
  const [radarLoading, setRadarLoading] = useState<boolean>(true);

  const supabase = useMemo(() => getSupabaseClient(), []);

  const loadRadar = useCallback(async () => {
    setRadarLoading(true);
    try {
      const res = await fetch("/api/radar", { cache: "no-store" });
      if (!res.ok) {
        setRadar({ ok: false, offline: true, error: `HTTP ${res.status}` });
        return;
      }
      const data = (await res.json()) as RadarResponse;
      setRadar(data);
    } catch {
      setRadar({ ok: false, offline: true, error: "Radar unreachable" });
    } finally {
      setRadarLoading(false);
    }
  }, []);

  const loadInitialData = useCallback(async () => {
    if (!supabase) {
      setLoading(false);
      return;
    }

    setLoading(true);
    setError(null);
    try {
      const todayIso = getIstTodayStartIso();

      const [proposalsRes, tradesRes, systemStateRes] = await Promise.all([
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
        supabase
          .from("system_state")
          .select("*")
          .eq("id", "default")
          .maybeSingle(),
      ]);

      if (proposalsRes.error) throw proposalsRes.error;
      if (tradesRes.error) throw tradesRes.error;
      if (systemStateRes.error) throw systemStateRes.error;

      setProposals((proposalsRes.data ?? []) as TradeProposalRow[]);
      setTrades((tradesRes.data ?? []) as ExecutedTradeRow[]);
      setSystemState((systemStateRes.data as SystemStateRow | null) ?? null);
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

  // Poll zero-API-cost in-memory scanner radar every 20s
  useEffect(() => {
    void loadRadar();
    const timer = setInterval(() => {
      void loadRadar();
    }, 20000);
    return () => clearInterval(timer);
  }, [loadRadar]);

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
      .on(
        "postgres_changes",
        {
          event: "*",
          schema: "public",
          table: "system_state",
          filter: "id=eq.default",
        },
        (payload) => {
          if (payload.eventType === "DELETE") {
            setSystemState(null);
            return;
          }
          const row = payload.new as SystemStateRow;
          if (row?.id) {
            setSystemState(row);
          }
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

  const tradingMode = systemState?.trading_mode ?? health.trading_mode ?? "ACTIVE";
  const pausedReason = systemState?.paused_reason ?? null;
  const accountEquity =
    systemState !== null ? Number(systemState.account_equity) : null;
  const peakEquity =
    systemState !== null
      ? Number(systemState.peak_equity)
      : health.peak_equity !== undefined
      ? Number(health.peak_equity)
      : null;
  const drawdownPct =
    accountEquity !== null && peakEquity !== null && peakEquity > 0
      ? Math.max(0, ((peakEquity - accountEquity) / peakEquity) * 100)
      : 0;
  const consecutiveLosses =
    systemState?.consecutive_losses ?? health.consecutive_losses ?? 0;
  const guardrailDailyPnl =
    systemState !== null
      ? Number(systemState.daily_realized_pnl)
      : health.daily_realized_pnl !== undefined
      ? Number(health.daily_realized_pnl)
      : todayRealizedPnl;
  const activeTier =
    (health.ok && !health.offline ? health.account_tier : undefined) ??
    radar?.account_tier ??
    health.account_tier;
  const activeRegime =
    (health.ok && !health.offline ? health.market_regime : undefined) ??
    radar?.market_regime ??
    health.market_regime;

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

      {/* Rulebook Guardrails Banner */}
      <section
        aria-label="Rulebook Guardrails"
        className={`rounded-xl border p-4 transition ${
          tradingMode === "PAUSED"
            ? "border-rose-500/45 bg-rose-500/10"
            : tradingMode === "LOCKED_DAILY"
            ? "border-amber-500/45 bg-amber-500/10"
            : "border-slate-800 bg-[#0f172a]"
        }`}
      >
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex flex-wrap items-center gap-2.5">
            {tradingMode === "ACTIVE" ? (
              <ShieldCheck className="h-5 w-5 shrink-0 text-emerald-400" />
            ) : (
              <ShieldAlert
                className={`h-5 w-5 shrink-0 ${
                  tradingMode === "PAUSED" ? "text-rose-400" : "text-amber-400"
                }`}
              />
            )}
            <span className="text-sm font-bold text-white">
              Rulebook Guardrails
            </span>
            <TradingModeBadge mode={tradingMode} />
            {activeTier && (
              <span className="inline-flex items-center rounded-md bg-violet-500/15 px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide text-violet-300 ring-1 ring-inset ring-violet-500/35">
                {activeTier}
              </span>
            )}
            {activeRegime != null && (
              <span
                className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide ring-1 ring-inset ${
                  activeRegime === 1
                    ? "bg-emerald-500/15 text-emerald-300 ring-emerald-500/35"
                    : activeRegime === 2
                    ? "bg-sky-500/15 text-sky-300 ring-sky-500/35"
                    : activeRegime === 3
                    ? "bg-amber-500/15 text-amber-300 ring-amber-500/35"
                    : "bg-rose-500/15 text-rose-300 ring-rose-500/35"
                }`}
              >
                Regime {activeRegime}
              </span>
            )}
            {pausedReason && (
              <span className="rounded-md bg-black/30 px-2.5 py-0.5 text-xs text-slate-200">
                {pausedReason}
              </span>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3 text-xs tabular-nums sm:flex sm:flex-wrap sm:items-center sm:gap-5">
            <div>
              <span className="text-slate-400">Equity / Peak: </span>
              <span className="font-semibold text-white">
                {accountEquity !== null ? formatInr(accountEquity) : "—"}
              </span>
              <span className="text-slate-500">
                {" "}
                / {peakEquity !== null ? formatInr(peakEquity) : "—"}
              </span>
              <span
                className={`ml-1.5 font-semibold ${
                  drawdownPct >= 15
                    ? "text-rose-400"
                    : drawdownPct >= 10
                    ? "text-amber-300"
                    : "text-slate-400"
                }`}
              >
                (-{drawdownPct.toFixed(1)}% DD)
              </span>
            </div>

            <div>
              <span className="text-slate-400">Consec. Losses: </span>
              <span
                className={`font-bold ${
                  consecutiveLosses >= 2
                    ? "text-rose-400"
                    : consecutiveLosses === 1
                    ? "text-amber-300"
                    : "text-emerald-300"
                }`}
              >
                {consecutiveLosses} / 2
              </span>
            </div>

            <div>
              <span className="text-slate-400">Daily PnL Cap: </span>
              <span
                className={`font-bold ${
                  guardrailDailyPnl <= -100
                    ? "text-rose-400"
                    : guardrailDailyPnl < 0
                    ? "text-amber-300"
                    : guardrailDailyPnl > 0
                    ? "text-emerald-400"
                    : "text-slate-200"
                }`}
              >
                {formatSignedInr(guardrailDailyPnl)}
              </span>
              <span className="text-slate-500"> / -₹100.00</span>
            </div>

            {systemState && (
              <div className="text-slate-400">
                Entries:{" "}
                <span className="font-medium text-slate-200">
                  Swing {systemState.daily_swing_entries}/1 · MIS{" "}
                  {systemState.daily_intraday_entries}/2
                </span>
              </div>
            )}
          </div>
        </div>
      </section>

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
            {radar?.ok && radar.window_label && (
              <span className="block truncate text-slate-400" title={radar.window_label}>
                {radar.window_label}
              </span>
            )}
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

      {/* Developing Setups & Market Window Radar */}
      <ScannerRadarSection
        radar={radar}
        health={health}
        loading={radarLoading}
        onRefresh={() => void loadRadar()}
      />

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
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold text-white">
                              {trade.symbol}
                            </span>
                            <TradeTypeBadge
                              tradeType={trade.trade_type}
                              productType={trade.product_type}
                            />
                            <StrategyBadge strategy={trade.strategy_name} />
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
                          <div className="flex flex-wrap items-center gap-1.5">
                            <TradeStatusBadge status={trade.status} />
                            <BreakevenBadge locked={trade.breakeven_locked} />
                          </div>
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
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-bold text-white">
                          {trade.symbol}
                        </span>
                        <SideBadge side={trade.side} />
                        <TradeTypeBadge
                          tradeType={trade.trade_type}
                          productType={trade.product_type}
                        />
                        <StrategyBadge strategy={trade.strategy_name} />
                        <span className="text-xs text-slate-400 tabular-nums">
                          x{trade.quantity}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <ModeBadge isPaper={trade.is_paper_trade} />
                        <TradeStatusBadge status={trade.status} />
                        <BreakevenBadge locked={trade.breakeven_locked} />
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
