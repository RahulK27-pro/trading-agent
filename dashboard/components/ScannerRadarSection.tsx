"use client";

import React, { useState } from "react";
import {
  ChevronDown,
  ChevronUp,
  Clock,
  Filter,
  Radar,
  RefreshCw,
} from "lucide-react";
import { SideBadge, StrategyBadge, TradeTypeBadge } from "@/components/StatusBadges";
import { formatInr, formatIstTime } from "@/lib/format";
import type { BackendHealth, RadarCandidate, RadarResponse } from "@/lib/types";

interface ScannerRadarSectionProps {
  radar: RadarResponse | null;
  health?: BackendHealth | null;
  loading: boolean;
  onRefresh: () => void;
}

function regimeBadgeClass(regime: number): string {
  if (regime === 1) {
    return "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30";
  }
  if (regime === 2) {
    return "bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-500/30";
  }
  if (regime === 3) {
    return "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30";
  }
  return "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30";
}

function blockerBadgeClass(blocker: string): string {
  const lower = blocker.toLowerCase();
  if (lower.includes("window closed") || lower.includes("market closed")) {
    return "bg-slate-700/60 text-slate-200 ring-1 ring-inset ring-slate-600/60";
  }
  if (lower.includes("warming up")) {
    return "bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-500/30";
  }
  if (lower.includes("nifty")) {
    return "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30";
  }
  if (lower.includes("rvol") || lower.includes("vwap")) {
    return "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30";
  }
  return "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30";
}

function formatVwapDist(dist: number | null): string {
  if (dist === null || !Number.isFinite(dist)) return "—";
  const sign = dist > 0 ? "+" : "";
  return `${sign}${dist.toFixed(2)}%`;
}

function pickGateCount(
  counts: Record<string, number> | undefined,
  ...keys: string[]
): number {
  if (!counts) return 0;
  for (const key of keys) {
    const val = counts[key];
    if (typeof val === "number" && Number.isFinite(val)) return val;
  }
  return 0;
}

function ReadinessBar({ score }: { score: number }) {
  const pct = Math.max(0, Math.min(100, Math.round(score)));
  const barColor =
    pct >= 75
      ? "bg-emerald-400"
      : pct >= 50
        ? "bg-amber-400"
        : "bg-slate-500";
  return (
    <div className="flex items-center gap-2">
      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-slate-800">
        <div
          className={`h-full rounded-full ${barColor}`}
          style={{ width: `${pct}%` }}
        />
      </div>
      <span className="text-xs font-semibold text-slate-200 tabular-nums">
        {pct}%
      </span>
    </div>
  );
}

export function ScannerRadarSection({
  radar,
  health,
  loading,
  onRefresh,
}: ScannerRadarSectionProps) {
  const [showRejections, setShowRejections] = useState(false);

  const candidates: RadarCandidate[] = radar?.candidates ?? [];
  const rejections = radar?.recent_rejections ?? [];
  const gateCounts = radar?.gate_counts;
  const triggersCount = pickGateCount(
    gateCounts,
    "triggers_evaluated",
    "triggers",
    "total_triggers",
    "triggers_received"
  );
  const safetyRejectedCount = pickGateCount(
    gateCounts,
    "safety",
    "safety_rejected",
    "operational_safety"
  );
  const regimeRejectedCount = pickGateCount(
    gateCounts,
    "regime",
    "regime_rejected",
    "market_regime"
  );
  const techRejectedCount = pickGateCount(
    gateCounts,
    "tech",
    "tech_rejected",
    "technical_rejected",
    "technical"
  );
  const newsRejectedCount = pickGateCount(
    gateCounts,
    "news",
    "news_rejected"
  );
  const riskRejectedCount = pickGateCount(
    gateCounts,
    "risk",
    "risk_rejected"
  );
  const proposalsCount = pickGateCount(
    gateCounts,
    "proposals",
    "proposals_created",
    "approved"
  );
  const isOffline = !radar || radar.offline || !radar.ok;

  const hasLiveHealth = Boolean(health && health.ok && !health.offline);
  const marketRegime =
    (hasLiveHealth ? health?.market_regime : undefined) ?? radar?.market_regime;
  const regimeLabel =
    (hasLiveHealth ? health?.regime_label : undefined) ?? radar?.regime_label;
  const sizeThrottle =
    (hasLiveHealth ? health?.size_throttle : undefined) ?? radar?.size_throttle;
  const accountTier =
    (hasLiveHealth ? health?.account_tier : undefined) ?? radar?.account_tier;
  const indiaVix =
    (hasLiveHealth ? health?.india_vix : undefined) ?? radar?.india_vix;

  const isActiveWindow =
    radar?.window_code === "GAP_AND_GO" ||
    radar?.window_code === "MORNING_ACTIVE" ||
    radar?.window_code === "PRIME_INSTITUTIONAL" ||
    radar?.window_code === "MORNING_MIS" ||
    radar?.window_code === "AFTERNOON_MIS" ||
    radar?.window_code === "CLOSING_SWING";

  return (
    <section aria-label="Scanner Radar" className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Radar className="h-4 w-4 text-sky-400" />
          <h2 className="text-base font-bold text-white sm:text-lg">
            Scanner Radar
          </h2>
          <span className="rounded-md bg-slate-800/90 px-2 py-0.5 text-[11px] font-medium text-slate-300">
            In-memory · 0 API calls
          </span>
        </div>

        <button
          type="button"
          onClick={onRefresh}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-[#0f172a] px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-700 hover:text-white"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          <span>Refresh</span>
        </button>
      </div>

      {/* Session Window & Nifty Regime Context Strip */}
      <div className="flex flex-col gap-2 rounded-xl border border-slate-800 bg-[#0f172a] p-3.5 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <Clock
            className={`h-4 w-4 shrink-0 ${isOffline
              ? "text-slate-500"
              : isActiveWindow
                ? "text-emerald-400"
                : "text-amber-400"
              }`}
          />
          <span className="font-semibold text-white">
            {isOffline
              ? radar?.error || "Radar offline"
              : radar?.window_label || "Checking window..."}
          </span>
          {!isOffline && radar?.next_window_label && (
            <span className="text-slate-400">
              · Next: {radar.next_window_label}
            </span>
          )}
        </div>

        {!isOffline && (
          <div className="flex flex-wrap items-center gap-2 text-[11px] tabular-nums">
            {marketRegime != null && (
              <span
                className={`rounded-md px-2 py-0.5 font-semibold ${regimeBadgeClass(
                  marketRegime
                )}`}
              >
                Regime {marketRegime} ({regimeLabel ?? "NEUTRAL"}) ·{" "}
                {Math.round((sizeThrottle ?? 1) * 100)}% Size
              </span>
            )}
            {accountTier && (
              <span className="rounded-md bg-violet-500/15 px-2 py-0.5 font-semibold text-violet-300 ring-1 ring-inset ring-violet-500/30">
                Tier: {accountTier}
              </span>
            )}
            {indiaVix != null && (
              <span
                className={`rounded-md px-2 py-0.5 font-semibold ring-1 ring-inset ${indiaVix > 25
                  ? "bg-rose-500/15 text-rose-300 ring-rose-500/30"
                  : indiaVix >= 22
                    ? "bg-amber-500/15 text-amber-300 ring-amber-500/30"
                    : "bg-slate-800/90 text-slate-300 ring-slate-700"
                  }`}
              >
                VIX {indiaVix.toFixed(1)}
              </span>
            )}
            <span
              className={`rounded-md px-2 py-0.5 font-semibold ${radar?.nifty_above_20_ema && radar?.nifty_above_50_ema
                ? "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30"
                : "bg-slate-800 text-slate-300 ring-1 ring-inset ring-slate-700"
                }`}
            >
              Nifty 20/50 EMA:{" "}
              {radar?.nifty_above_20_ema ? "20✓" : "20✗"} ·{" "}
              {radar?.nifty_above_50_ema ? "50✓" : "50✗"}
            </span>
            <span className="rounded-md bg-slate-800/90 px-2 py-0.5 font-medium text-slate-300 ring-1 ring-inset ring-slate-700">
              Warmed {radar?.warmed_up_count ?? 0}/{radar?.screened_count ?? 0}
            </span>
          </div>
        )}
      </div>

      {/* Developing Setups */}
      {isOffline ? (
        <div className="rounded-xl border border-slate-800 bg-[#0f172a]/60 p-6 text-center text-xs text-slate-400">
          Scanner radar unavailable while backend is unreachable.
        </div>
      ) : candidates.length === 0 ? (
        <div className="rounded-xl border border-slate-800 bg-[#0f172a]/60 p-6 text-center text-xs text-slate-400">
          No screened stocks currently have cached intraday stats or price range
          match. Radar updates automatically once live ticks and daily stats
          populate.
        </div>
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#0f172a]">
          <div className="hidden overflow-x-auto md:block">
            <table className="w-full border-collapse text-left text-sm">
              <thead>
                <tr className="border-b border-slate-800 bg-[#070b14]/60 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                  <th className="px-4 py-2.5">Symbol</th>
                  <th className="px-4 py-2.5">Likely Setup</th>
                  <th className="px-4 py-2.5 text-right">LTP</th>
                  <th className="px-4 py-2.5 text-right">RVOL</th>
                  <th className="px-4 py-2.5 text-right">ADR%</th>
                  <th className="px-4 py-2.5 text-right">VWAP Dist</th>
                  <th className="px-4 py-2.5">Readiness</th>
                  <th className="px-4 py-2.5">Status / Blocker</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/80">
                {candidates.map((c) => (
                  <tr
                    key={c.upstox_key}
                    className="transition hover:bg-[#162036]/50"
                  >
                    <td className="px-4 py-2.5">
                      <span className="font-semibold text-white">
                        {c.symbol}
                      </span>
                      <div className="text-[11px] text-slate-500 tabular-nums">
                        {c.bars_1m}/{c.min_bars_required} bars · Gap{" "}
                        {c.gap_pct > 0 ? "+" : ""}
                        {c.gap_pct.toFixed(2)}%
                      </div>
                    </td>
                    <td className="px-4 py-2.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {c.likely_side && <SideBadge side={c.likely_side} />}
                        <TradeTypeBadge tradeType={c.likely_trade_type} />
                        <StrategyBadge strategy={c.likely_setup} />
                      </div>
                    </td>
                    <td className="px-4 py-2.5 text-right font-medium text-slate-200 tabular-nums">
                      {formatInr(c.ltp)}
                    </td>
                    <td
                      className={`px-4 py-2.5 text-right font-semibold tabular-nums ${c.rvol >= 2.0
                        ? "text-emerald-400"
                        : c.rvol >= 1.5
                          ? "text-amber-300"
                          : "text-slate-300"
                        }`}
                    >
                      {c.rvol.toFixed(2)}x
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs text-slate-300 tabular-nums">
                      {c.adr_pct.toFixed(2)}%
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs text-slate-300 tabular-nums">
                      {formatVwapDist(c.vwap_dist_pct)}
                    </td>
                    <td className="px-4 py-2.5">
                      <ReadinessBar score={c.readiness_score} />
                    </td>
                    <td className="px-4 py-2.5">
                      <span
                        className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-medium ${blockerBadgeClass(
                          c.blocker
                        )}`}
                      >
                        {c.blocker}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* Mobile Cards */}
          <div className="divide-y divide-slate-800/80 md:hidden">
            {candidates.map((c) => (
              <div key={c.upstox_key} className="space-y-2 p-3.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-bold text-white">{c.symbol}</span>
                    {c.likely_side && <SideBadge side={c.likely_side} />}
                    <TradeTypeBadge tradeType={c.likely_trade_type} />
                    <StrategyBadge strategy={c.likely_setup} />
                  </div>
                  <span className="text-xs font-semibold text-slate-200 tabular-nums">
                    {formatInr(c.ltp)}
                  </span>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 text-xs tabular-nums">
                  <span className="text-slate-400">
                    RVOL{" "}
                    <strong
                      className={
                        c.rvol >= 2.0 ? "text-emerald-400" : "text-slate-200"
                      }
                    >
                      {c.rvol.toFixed(2)}x
                    </strong>{" "}
                    · ADR {c.adr_pct.toFixed(1)}% · VWAP{" "}
                    {formatVwapDist(c.vwap_dist_pct)}
                  </span>
                  <ReadinessBar score={c.readiness_score} />
                </div>

                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] text-slate-500 tabular-nums">
                    {c.bars_1m}/{c.min_bars_required} bars
                  </span>
                  <span
                    className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-medium ${blockerBadgeClass(
                      c.blocker
                    )}`}
                  >
                    {c.blocker}
                  </span>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Today's Gate-3 Pipeline Funnel & Recent In-Memory Rejections */}
      {(triggersCount > 0 || rejections.length > 0) && (
        <div className="rounded-xl border border-slate-800 bg-[#0f172a]">
          {triggersCount > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 px-4 py-2.5 text-[11px] tabular-nums">
              <span className="mr-1 font-semibold text-slate-300">
                Today&apos;s Pipeline Funnel:
              </span>
              <span className="rounded-md bg-sky-500/15 px-2 py-0.5 font-semibold text-sky-300 ring-1 ring-inset ring-sky-500/30">
                Triggers: {triggersCount}
              </span>
              {safetyRejectedCount > 0 && (
                <span className="rounded-md bg-slate-800 px-2 py-0.5 font-medium text-slate-300 ring-1 ring-inset ring-slate-700">
                  Safety: {safetyRejectedCount}
                </span>
              )}
              {regimeRejectedCount > 0 && (
                <span className="rounded-md bg-slate-800 px-2 py-0.5 font-medium text-slate-300 ring-1 ring-inset ring-slate-700">
                  Regime: {regimeRejectedCount}
                </span>
              )}
              <span className="rounded-md bg-amber-500/15 px-2 py-0.5 font-semibold text-amber-300 ring-1 ring-inset ring-amber-500/30">
                Tech: {techRejectedCount}
              </span>
              <span className="rounded-md bg-amber-500/15 px-2 py-0.5 font-semibold text-amber-300 ring-1 ring-inset ring-amber-500/30">
                News: {newsRejectedCount}
              </span>
              <span className="rounded-md bg-rose-500/15 px-2 py-0.5 font-semibold text-rose-300 ring-1 ring-inset ring-rose-500/30">
                Risk: {riskRejectedCount}
              </span>
              <span
                className={`rounded-md px-2 py-0.5 font-semibold ring-1 ring-inset ${proposalsCount > 0
                  ? "bg-emerald-500/15 text-emerald-300 ring-emerald-500/30"
                  : "bg-slate-800 text-slate-300 ring-slate-700"
                  }`}
              >
                Proposals: {proposalsCount}
              </span>
            </div>
          )}

          {rejections.length > 0 && (
            <>
              <button
                type="button"
                onClick={() => setShowRejections((prev) => !prev)}
                className={`flex w-full items-center justify-between px-4 py-2.5 text-left text-xs font-semibold text-slate-300 transition hover:text-white ${triggersCount > 0 ? "border-t border-slate-800" : ""
                  }`}
              >
                <span className="inline-flex items-center gap-2">
                  <Filter className="h-3.5 w-3.5 text-amber-400" />
                  <span>
                    Recent Gate-3 Filtered Triggers ({rejections.length})
                  </span>
                </span>
                {showRejections ? (
                  <ChevronUp className="h-4 w-4 text-slate-400" />
                ) : (
                  <ChevronDown className="h-4 w-4 text-slate-400" />
                )}
              </button>

              {showRejections && (
                <div className="divide-y divide-slate-800/80 border-t border-slate-800">
                  {rejections.map((item, idx) => (
                    <div
                      key={`${item.symbol}-${item.rejected_at}-${idx}`}
                      className="flex flex-col gap-1 px-4 py-2.5 text-xs sm:flex-row sm:items-center sm:justify-between"
                    >
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-bold text-white">{item.symbol}</span>
                        <TradeTypeBadge tradeType={item.trade_type} />
                        <StrategyBadge strategy={item.strategy_name} />
                        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                          {item.stage}
                        </span>
                        <span className="text-slate-400">{item.reason}</span>
                      </div>
                      <span className="shrink-0 text-[11px] text-slate-500 tabular-nums">
                        {formatIstTime(item.rejected_at)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </section>
  );
}
