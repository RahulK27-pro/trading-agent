"use client";

import React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  ListChecks,
  ScrollText,
  Wifi,
  WifiOff,
  RefreshCw,
} from "lucide-react";
import { useBackendHealth } from "@/components/HealthProvider";

const NAV_ITEMS = [
  { href: "/", label: "Dashboard", icon: Activity },
  { href: "/watchlist", label: "Watchlist", icon: ListChecks },
  { href: "/logs", label: "Audit Logs", icon: ScrollText },
] as const;

export function BackendStatusPill() {
  const { health, loading, refreshHealth } = useBackendHealth();

  if (loading && health.offline) {
    return (
      <div className="inline-flex items-center gap-2 rounded-full border border-slate-700/80 bg-slate-900/90 px-3 py-1 text-xs font-medium text-slate-400">
        <RefreshCw className="h-3.5 w-3.5 animate-spin text-slate-400" />
        <span>Checking VPS...</span>
      </div>
    );
  }

  if (health.offline || !health.ok) {
    return (
      <button
        type="button"
        onClick={() => void refreshHealth()}
        title={health.error || "Backend offline — click to retry"}
        className="inline-flex items-center gap-2 rounded-full border border-rose-500/30 bg-rose-500/10 px-3 py-1 text-xs font-medium text-rose-300 transition hover:bg-rose-500/20"
      >
        <WifiOff className="h-3.5 w-3.5 text-rose-400" />
        <span>VPS Offline</span>
      </button>
    );
  }

  const isPaper = health.paper_trading !== false;
  const wsConnected = Boolean(health.websocket_connected);

  return (
    <button
      type="button"
      onClick={() => void refreshHealth()}
      title="Click to refresh backend status"
      className="inline-flex items-center gap-2 rounded-full border border-slate-700/80 bg-[#0f172a] px-2.5 py-1 text-xs font-medium transition hover:border-slate-600"
    >
      <span
        className={`rounded-full px-2 py-0.5 text-[11px] font-semibold tracking-wide ${
          isPaper
            ? "bg-amber-500/15 text-amber-300 ring-1 ring-inset ring-amber-500/30"
            : "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30"
        }`}
      >
        {isPaper ? "PAPER" : "LIVE"}
      </span>
      <span className="inline-flex items-center gap-1.5 text-slate-300">
        {wsConnected ? (
          <>
            <span className="h-2 w-2 rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]" />
            <Wifi className="h-3.5 w-3.5 text-emerald-400" />
            <span className="hidden sm:inline">WS Live</span>
          </>
        ) : (
          <>
            <span className="h-2 w-2 rounded-full bg-slate-500" />
            <span className="hidden sm:inline text-slate-400">WS Idle</span>
          </>
        )}
      </span>
    </button>
  );
}

export function Navbar() {
  const pathname = usePathname();

  return (
    <>
      {/* Top Desktop & Mobile Header */}
      <header className="sticky top-0 z-40 border-b border-slate-800/80 bg-[#070b14]/90 backdrop-blur-md">
        <div className="mx-auto flex h-14 max-w-7xl items-center justify-between px-4 sm:px-6">
          <div className="flex items-center gap-6">
            <Link
              href="/"
              className="flex items-center gap-2.5 text-slate-100 transition hover:opacity-90"
            >
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img
                src="/icon.svg"
                alt="TradePulse AI"
                className="h-7 w-7 rounded-lg border border-slate-700/70"
              />
              <div className="flex items-baseline gap-1.5">
                <span className="text-sm font-bold tracking-tight text-white sm:text-base">
                  TradePulse
                </span>
                <span className="text-[11px] font-semibold uppercase tracking-wider text-emerald-400">
                  AI
                </span>
              </div>
            </Link>

            {/* Desktop Nav Links */}
            <nav className="hidden items-center gap-1 md:flex" aria-label="Primary">
              {NAV_ITEMS.map(({ href, label, icon: Icon }) => {
                const active =
                  href === "/" ? pathname === "/" : pathname.startsWith(href);
                return (
                  <Link
                    key={href}
                    href={href}
                    className={`inline-flex items-center gap-2 rounded-lg px-3 py-1.5 text-sm font-medium transition ${
                      active
                        ? "bg-[#0f172a] text-emerald-400 ring-1 ring-inset ring-slate-700/80"
                        : "text-slate-400 hover:bg-slate-900/60 hover:text-slate-200"
                    }`}
                  >
                    <Icon className="h-4 w-4" />
                    <span>{label}</span>
                  </Link>
                );
              })}
            </nav>
          </div>

          <div className="flex items-center gap-3">
            <BackendStatusPill />
          </div>
        </div>
      </header>

      {/* Mobile Bottom Tab Bar (PWA Ergonomics) */}
      <nav
        aria-label="Mobile Navigation"
        className="fixed inset-x-0 bottom-0 z-40 border-t border-slate-800/90 bg-[#070b14]/95 backdrop-blur-md md:hidden"
      >
        <div className="grid h-16 grid-cols-3">
          {NAV_ITEMS.map(({ href, label, icon: Icon }) => {
            const active =
              href === "/" ? pathname === "/" : pathname.startsWith(href);
            return (
              <Link
                key={href}
                href={href}
                className={`flex flex-col items-center justify-center gap-1 text-[11px] font-medium transition ${
                  active
                    ? "text-emerald-400"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Icon
                  className={`h-5 w-5 ${
                    active ? "text-emerald-400" : "text-slate-400"
                  }`}
                />
                <span>{label}</span>
              </Link>
            );
          })}
        </div>
      </nav>
    </>
  );
}
