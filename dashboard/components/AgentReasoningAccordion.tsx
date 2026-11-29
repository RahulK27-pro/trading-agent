"use client";

import React, { useState } from "react";
import {
  ChevronDown,
  ChevronUp,
  Cpu,
  Newspaper,
  ShieldCheck,
  BarChart3,
} from "lucide-react";
import { formatInr, formatNumber } from "@/lib/format";
import type { AgentReasoning } from "@/lib/types";

interface AgentReasoningAccordionProps {
  reasoning: AgentReasoning | null | undefined;
  defaultOpen?: boolean;
  compact?: boolean;
}

export function AgentReasoningAccordion({
  reasoning,
  defaultOpen = false,
  compact = false,
}: AgentReasoningAccordionProps) {
  const [open, setOpen] = useState(defaultOpen);

  const scanner = reasoning?.scanner;
  const technical = reasoning?.technical;
  const news = reasoning?.news;
  const risk = reasoning?.risk;

  const hasAnySection = Boolean(scanner || technical || news || risk);
  if (!hasAnySection) {
    return null;
  }

  return (
    <div className="rounded-lg border border-slate-800/90 bg-[#070b14]/70">
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center justify-between px-3.5 py-2.5 text-left text-xs font-semibold text-slate-300 transition hover:text-white"
      >
        <span className="flex items-center gap-2">
          <Cpu className="h-3.5 w-3.5 text-emerald-400" />
          <span>Agent Reasoning</span>
          {technical?.confidence !== undefined && (
            <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] font-medium text-emerald-300 tabular-nums">
              {Math.round(technical.confidence * 100)}% conf
            </span>
          )}
          {technical?.setup_quality && (
            <span className="hidden rounded bg-slate-800 px-1.5 py-0.5 text-[11px] font-medium text-slate-300 sm:inline">
              {technical.setup_quality}
            </span>
          )}
        </span>
        {open ? (
          <ChevronUp className="h-4 w-4 text-slate-400" />
        ) : (
          <ChevronDown className="h-4 w-4 text-slate-400" />
        )}
      </button>

      {open && (
        <div
          className={`grid gap-3 border-t border-slate-800/80 p-3.5 text-xs ${
            compact ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2"
          }`}
        >
          {/* Technical Analyst */}
          {technical && (
            <div className="rounded-lg border border-slate-800/80 bg-[#0f172a]/70 p-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="flex items-center gap-1.5 font-semibold text-sky-300">
                  <Cpu className="h-3.5 w-3.5" />
                  Technical Analyst
                </span>
                {technical.nifty_trend && (
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-semibold text-slate-300">
                    NIFTY: {technical.nifty_trend}
                  </span>
                )}
              </div>
              {technical.summary && (
                <p className="mb-2 leading-relaxed text-slate-300">
                  {technical.summary}
                </p>
              )}
              <div className="grid grid-cols-2 gap-2 text-[11px] text-slate-400 tabular-nums">
                <div>
                  Support:{" "}
                  <span className="text-slate-200">
                    {technical.support_level !== undefined
                      ? formatInr(technical.support_level)
                      : "—"}
                  </span>
                </div>
                <div>
                  Resistance:{" "}
                  <span className="text-slate-200">
                    {technical.resistance_level !== undefined
                      ? formatInr(technical.resistance_level)
                      : "—"}
                  </span>
                </div>
              </div>
            </div>
          )}

          {/* News & Headlines */}
          {news && (
            <div className="rounded-lg border border-slate-800/80 bg-[#0f172a]/70 p-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="flex items-center gap-1.5 font-semibold text-amber-300">
                  <Newspaper className="h-3.5 w-3.5" />
                  News &amp; Headlines
                </span>
                <div className="flex items-center gap-1.5">
                  {news.sentiment && (
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-semibold text-slate-200">
                      {news.sentiment}
                    </span>
                  )}
                  {news.risk_flag && (
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                        news.risk_flag === "NONE"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : "bg-rose-500/15 text-rose-300"
                      }`}
                    >
                      {news.risk_flag}
                    </span>
                  )}
                </div>
              </div>
              {news.summary && (
                <p className="mb-2 leading-relaxed text-slate-300">
                  {news.summary}
                </p>
              )}
              {Array.isArray(news.headlines) && news.headlines.length > 0 && (
                <ul className="space-y-1 text-[11px] text-slate-400">
                  {news.headlines.map((headline, idx) => (
                    <li key={idx} className="flex items-start gap-1.5">
                      <span className="mt-1 h-1 w-1 shrink-0 rounded-full bg-slate-500" />
                      <span>{headline}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {/* Risk Manager */}
          {risk && (
            <div className="rounded-lg border border-slate-800/80 bg-[#0f172a]/70 p-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="flex items-center gap-1.5 font-semibold text-emerald-300">
                  <ShieldCheck className="h-3.5 w-3.5" />
                  Risk Manager
                </span>
                {risk.approved !== undefined && (
                  <span
                    className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                      risk.approved
                        ? "bg-emerald-500/15 text-emerald-300"
                        : "bg-rose-500/15 text-rose-300"
                    }`}
                  >
                    {risk.approved ? "APPROVED" : "REJECTED"}
                  </span>
                )}
              </div>
              <div className="grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11px] text-slate-400 tabular-nums">
                <div>
                  Capital:{" "}
                  <span className="text-slate-200">
                    {risk.capital_required !== undefined
                      ? formatInr(risk.capital_required)
                      : "—"}
                  </span>
                </div>
                <div>
                  Risk Amt:{" "}
                  <span className="text-rose-300">
                    {risk.risk_amount !== undefined
                      ? formatInr(risk.risk_amount)
                      : "—"}
                  </span>
                </div>
                <div>
                  Avail Margin:{" "}
                  <span className="text-slate-200">
                    {risk.available_margin !== undefined
                      ? formatInr(risk.available_margin)
                      : "—"}
                  </span>
                </div>
                <div>
                  Open Pos:{" "}
                  <span className="text-slate-200">
                    {risk.open_positions_count ?? "—"}
                  </span>
                </div>
              </div>
              {risk.rejection_reason && (
                <p className="mt-2 rounded bg-rose-500/10 px-2 py-1 text-[11px] text-rose-300">
                  {risk.rejection_reason}
                </p>
              )}
            </div>
          )}

          {/* Quant Scanner */}
          {scanner && (
            <div className="rounded-lg border border-slate-800/80 bg-[#0f172a]/70 p-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="flex items-center gap-1.5 font-semibold text-violet-300">
                  <BarChart3 className="h-3.5 w-3.5" />
                  Quant Scanner
                </span>
                {scanner.volume_ratio !== undefined && (
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-semibold text-slate-200 tabular-nums">
                    Vol {scanner.volume_ratio.toFixed(2)}x
                  </span>
                )}
              </div>
              <div className="mb-2 grid grid-cols-3 gap-2 text-[11px] text-slate-400 tabular-nums">
                <div>
                  VWAP:{" "}
                  <span className="text-slate-200">
                    {scanner.vwap !== undefined ? formatNumber(scanner.vwap) : "—"}
                  </span>
                </div>
                <div>
                  EMA9:{" "}
                  <span className="text-slate-200">
                    {scanner.ema_9 !== undefined ? formatNumber(scanner.ema_9) : "—"}
                  </span>
                </div>
                <div>
                  EMA21:{" "}
                  <span className="text-slate-200">
                    {scanner.ema_21 !== undefined ? formatNumber(scanner.ema_21) : "—"}
                  </span>
                </div>
                <div>
                  RSI(14):{" "}
                  <span className="text-slate-200">
                    {scanner.rsi_14 !== undefined ? scanner.rsi_14.toFixed(1) : "—"}
                  </span>
                </div>
                <div className="col-span-2">
                  Vol:{" "}
                  <span className="text-slate-200">
                    {scanner.volume !== undefined ? formatNumber(scanner.volume) : "—"}
                  </span>
                </div>
              </div>
              {Array.isArray(scanner.reasons) && scanner.reasons.length > 0 && (
                <ul className="space-y-1 text-[11px] text-slate-400">
                  {scanner.reasons.map((reason, idx) => (
                    <li key={idx} className="flex items-start gap-1.5">
                      <span className="mt-1 h-1 w-1 shrink-0 rounded-full bg-emerald-400/80" />
                      <span>{reason}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
