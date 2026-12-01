"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Calendar,
  CheckCircle2,
  Clock,
  Download,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  Trash2,
  X,
} from "lucide-react";
import { formatIstDateTime, getErrorMessage } from "@/lib/format";
import { getSupabaseClient } from "@/lib/supabase";
import type { RadarResponse, WatchlistRow } from "@/lib/types";

const ISIN_REGEX = /^[A-Z]{2}[A-Z0-9]{9}[0-9]$/;

type WatchlistFilter =
  | "ALL"
  | "SCREENED"
  | "ACTIVE"
  | "PAUSED"
  | "PENDING_SYNC"
  | "FROZEN_ASM";

interface SyncNifty200Result {
  constituents?: number;
  upserted?: number;
  matched_upstox?: number;
  matched_groww?: number;
  message?: string;
}

const FILTER_TABS: ReadonlyArray<{ key: WatchlistFilter; label: string }> = [
  { key: "ALL", label: "All" },
  { key: "SCREENED", label: "Screened Today" },
  { key: "ACTIVE", label: "Active" },
  { key: "PAUSED", label: "Paused" },
  { key: "PENDING_SYNC", label: "Pending Sync" },
  { key: "FROZEN_ASM", label: "Frozen / ASM" },
];

function matchesWatchlistFilter(
  row: WatchlistRow,
  filter: WatchlistFilter,
  screenedSet: Set<string>
): boolean {
  switch (filter) {
    case "SCREENED":
      return screenedSet.has(row.symbol.toUpperCase());
    case "ACTIVE":
      return row.is_active;
    case "PAUSED":
      return !row.is_active;
    case "PENDING_SYNC":
      return !(row.upstox_key && row.groww_symbol);
    case "FROZEN_ASM":
      return Boolean(row.is_frozen || row.is_asm_gsm);
    case "ALL":
    default:
      return true;
  }
}

export default function WatchlistPage() {
  const supabase = useMemo(() => getSupabaseClient(), []);

  const [rows, setRows] = useState<WatchlistRow[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [syncingNifty200, setSyncingNifty200] = useState(false);
  const [syncBanner, setSyncBanner] = useState<SyncNifty200Result | null>(null);

  const [searchQuery, setSearchQuery] = useState("");
  const [activeFilter, setActiveFilter] = useState<WatchlistFilter>("ALL");
  const [screenedSymbols, setScreenedSymbols] = useState<string[]>([]);

  const [symbol, setSymbol] = useState("");
  const [isin, setIsin] = useState("");
  const [companyName, setCompanyName] = useState("");
  const [nextEarningsDate, setNextEarningsDate] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);

  const fetchWatchlist = useCallback(async () => {
    if (!supabase) {
      setLoading(false);
      return;
    }

    setLoading(true);
    setError(null);
    try {
      const { data, error: fetchError } = await supabase
        .from("watchlist")
        .select("*")
        .order("is_active", { ascending: false })
        .order("symbol", { ascending: true });

      if (fetchError) throw fetchError;
      setRows((data ?? []) as WatchlistRow[]);
    } catch (err) {
      setError(getErrorMessage(err, "Failed to load watchlist"));
    } finally {
      setLoading(false);
    }
  }, [supabase]);

  useEffect(() => {
    void fetchWatchlist();
    fetch("/api/radar", { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : null))
      .then((data: RadarResponse | null) => {
        if (data?.ok && Array.isArray(data.screened_symbols)) {
          setScreenedSymbols(data.screened_symbols);
        }
      })
      .catch(() => {});
  }, [fetchWatchlist]);

  async function handleAddStock(e: React.FormEvent) {
    e.preventDefault();
    if (!supabase) return;

    const cleanSymbol = symbol.trim().toUpperCase();
    const cleanIsin = isin.trim().toUpperCase();
    const cleanCompany = companyName.trim();

    if (!cleanSymbol) {
      setError("NSE trading symbol is required (e.g., RELIANCE).");
      return;
    }
    if (!ISIN_REGEX.test(cleanIsin)) {
      setError("Enter a valid 12-character ISIN (e.g., INE002A01018).");
      return;
    }

    setSubmitting(true);
    setError(null);

    try {
      const { data, error: insertError } = await supabase
        .from("watchlist")
        .insert({
          symbol: cleanSymbol,
          isin: cleanIsin,
          company_name: cleanCompany || null,
          next_earnings_date: nextEarningsDate.trim() || null,
          exchange: "NSE",
          is_active: true,
        })
        .select("*")
        .single();

      if (insertError) throw insertError;

      setRows((prev) => [data as WatchlistRow, ...prev]);
      setSymbol("");
      setIsin("");
      setCompanyName("");
      setNextEarningsDate("");
    } catch (err) {
      setError(getErrorMessage(err, "Failed to add stock to watchlist"));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleToggleActive(row: WatchlistRow) {
    if (!supabase) return;
    const nextActive = !row.is_active;

    setBusyId(row.id);
    setError(null);
    setRows((prev) =>
      prev.map((item) =>
        item.id === row.id ? { ...item, is_active: nextActive } : item
      )
    );

    try {
      const { error: updateError } = await supabase
        .from("watchlist")
        .update({ is_active: nextActive })
        .eq("id", row.id);

      if (updateError) throw updateError;
    } catch (err) {
      // Rollback on failure
      setRows((prev) =>
        prev.map((item) =>
          item.id === row.id ? { ...item, is_active: row.is_active } : item
        )
      );
      setError(getErrorMessage(err, "Failed to update watchlist status"));
    } finally {
      setBusyId(null);
    }
  }

  async function handleUpdateEarningsDate(row: WatchlistRow, rawDate: string) {
    if (!supabase) return;
    const nextDate = rawDate.trim() || null;
    if ((row.next_earnings_date ?? null) === nextDate) return;

    setBusyId(row.id);
    setError(null);
    const prevDate = row.next_earnings_date ?? null;
    setRows((prev) =>
      prev.map((item) =>
        item.id === row.id ? { ...item, next_earnings_date: nextDate } : item
      )
    );

    try {
      const { error: updateError } = await supabase
        .from("watchlist")
        .update({ next_earnings_date: nextDate })
        .eq("id", row.id);

      if (updateError) throw updateError;
    } catch (err) {
      setRows((prev) =>
        prev.map((item) =>
          item.id === row.id ? { ...item, next_earnings_date: prevDate } : item
        )
      );
      setError(getErrorMessage(err, "Failed to update earnings date"));
    } finally {
      setBusyId(null);
    }
  }

  async function handleDelete(row: WatchlistRow) {
    if (!supabase) return;

    setBusyId(row.id);
    setError(null);
    const snapshot = rows;
    setRows((prev) => prev.filter((item) => item.id !== row.id));

    try {
      const { error: deleteError } = await supabase
        .from("watchlist")
        .delete()
        .eq("id", row.id);

      if (deleteError) throw deleteError;
    } catch (err) {
      setRows(snapshot);
      setError(getErrorMessage(err, "Failed to remove stock"));
    } finally {
      setBusyId(null);
    }
  }

  async function handleSyncNifty200() {
    setSyncingNifty200(true);
    setError(null);
    setSyncBanner(null);

    try {
      const res = await fetch("/api/watchlist/sync-nifty200", {
        method: "POST",
      });
      const payload = (await res.json().catch(() => ({}))) as SyncNifty200Result & {
        detail?: string;
        message?: string;
      };

      if (!res.ok) {
        throw new Error(
          payload.message ||
            payload.detail ||
            `Nifty 200 sync failed (HTTP ${res.status})`
        );
      }

      setSyncBanner(payload);
      await fetchWatchlist();
    } catch (err) {
      setError(getErrorMessage(err, "Failed to sync Nifty 200 watchlist"));
    } finally {
      setSyncingNifty200(false);
    }
  }

  const screenedSet = useMemo(
    () => new Set(screenedSymbols.map((s) => s.toUpperCase())),
    [screenedSymbols]
  );

  const filterCounts = useMemo(() => {
    const counts: Record<WatchlistFilter, number> = {
      ALL: rows.length,
      SCREENED: 0,
      ACTIVE: 0,
      PAUSED: 0,
      PENDING_SYNC: 0,
      FROZEN_ASM: 0,
    };

    for (const row of rows) {
      if (screenedSet.has(row.symbol.toUpperCase())) {
        counts.SCREENED += 1;
      }
      if (row.is_active) {
        counts.ACTIVE += 1;
      } else {
        counts.PAUSED += 1;
      }
      if (!(row.upstox_key && row.groww_symbol)) {
        counts.PENDING_SYNC += 1;
      }
      if (row.is_frozen || row.is_asm_gsm) {
        counts.FROZEN_ASM += 1;
      }
    }

    return counts;
  }, [rows, screenedSet]);

  const filteredRows = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    return rows.filter((row) => {
      if (!matchesWatchlistFilter(row, activeFilter, screenedSet)) {
        return false;
      }
      if (!query) {
        return true;
      }
      return (
        row.symbol.toLowerCase().includes(query) ||
        row.isin.toLowerCase().includes(query) ||
        (row.company_name ?? "").toLowerCase().includes(query)
      );
    });
  }, [rows, activeFilter, searchQuery, screenedSet]);

  const activeCount = filterCounts.ACTIVE;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-white">NSE Watchlist</h1>
          <p className="mt-0.5 text-xs text-slate-400">
            Manage equities synced via ISIN between Upstox WS v3 and Groww.
            Daily sync runs at 08:45 AM IST.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          <span className="rounded-full border border-slate-800 bg-[#0f172a] px-3 py-1 text-xs font-semibold text-slate-300 tabular-nums">
            {activeCount} Active / {rows.length} Total
          </span>
          <button
            type="button"
            disabled={syncingNifty200 || loading}
            onClick={() => void handleSyncNifty200()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-xs font-semibold text-emerald-300 transition hover:bg-emerald-500/25 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {syncingNifty200 ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="h-3.5 w-3.5" />
            )}
            <span>{syncingNifty200 ? "Syncing Nifty 200..." : "Sync Nifty 200"}</span>
          </button>
          <button
            type="button"
            disabled={loading || syncingNifty200}
            onClick={() => void fetchWatchlist()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-[#0f172a] px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-700 hover:text-white disabled:cursor-not-allowed disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            <span>Refresh</span>
          </button>
        </div>
      </div>

      {syncBanner && (
        <div className="flex items-center justify-between gap-3 rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-200">
          <div className="flex items-center gap-2.5">
            <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-400" />
            <span>
              Nifty 200 synced:{" "}
              <strong className="font-semibold text-white tabular-nums">
                {syncBanner.constituents ?? 0}
              </strong>{" "}
              constituents,{" "}
              <strong className="font-semibold text-white tabular-nums">
                {syncBanner.upserted ?? 0}
              </strong>{" "}
              upserted,{" "}
              <strong className="font-semibold text-white tabular-nums">
                {syncBanner.matched_upstox ?? 0}
              </strong>{" "}
              matched Upstox.
            </span>
          </div>
          <button
            type="button"
            onClick={() => setSyncBanner(null)}
            aria-label="Dismiss sync status"
            className="rounded p-1 text-emerald-300/80 transition hover:bg-emerald-500/20 hover:text-emerald-100"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {error && (
        <div className="flex items-center gap-2.5 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
          <AlertCircle className="h-4 w-4 shrink-0 text-rose-400" />
          <span>{error}</span>
        </div>
      )}

      {/* Add Stock Form */}
      <section className="rounded-xl border border-slate-800 bg-[#0f172a] p-4 sm:p-5">
        <h2 className="mb-3 text-sm font-semibold text-white">
          Add NSE Equity
        </h2>
        <form
          onSubmit={(e) => void handleAddStock(e)}
          className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5"
        >
          <div>
            <label
              htmlFor="symbol-input"
              className="mb-1 block text-[11px] font-medium uppercase tracking-wider text-slate-400"
            >
              Symbol *
            </label>
            <input
              id="symbol-input"
              type="text"
              value={symbol}
              onChange={(e) => setSymbol(e.target.value)}
              placeholder="RELIANCE"
              required
              className="w-full rounded-lg border border-slate-700/80 bg-[#070b14] px-3 py-2 text-sm uppercase text-white placeholder-slate-500 focus:border-emerald-500 focus:outline-none"
            />
          </div>

          <div>
            <label
              htmlFor="isin-input"
              className="mb-1 block text-[11px] font-medium uppercase tracking-wider text-slate-400"
            >
              ISIN *
            </label>
            <input
              id="isin-input"
              type="text"
              value={isin}
              onChange={(e) => setIsin(e.target.value)}
              placeholder="INE002A01018"
              maxLength={12}
              required
              className="w-full rounded-lg border border-slate-700/80 bg-[#070b14] px-3 py-2 font-mono text-sm uppercase text-white placeholder-slate-500 focus:border-emerald-500 focus:outline-none"
            />
          </div>

          <div>
            <label
              htmlFor="company-input"
              className="mb-1 block text-[11px] font-medium uppercase tracking-wider text-slate-400"
            >
              Company Name
            </label>
            <input
              id="company-input"
              type="text"
              value={companyName}
              onChange={(e) => setCompanyName(e.target.value)}
              placeholder="Reliance Industries Ltd"
              className="w-full rounded-lg border border-slate-700/80 bg-[#070b14] px-3 py-2 text-sm text-white placeholder-slate-500 focus:border-emerald-500 focus:outline-none"
            />
          </div>

          <div>
            <label
              htmlFor="earnings-input"
              className="mb-1 block text-[11px] font-medium uppercase tracking-wider text-slate-400"
            >
              Next Earnings (Opt)
            </label>
            <input
              id="earnings-input"
              type="date"
              value={nextEarningsDate}
              onChange={(e) => setNextEarningsDate(e.target.value)}
              className="w-full rounded-lg border border-slate-700/80 bg-[#070b14] px-3 py-2 text-sm text-white focus:border-emerald-500 focus:outline-none [color-scheme:dark]"
            />
          </div>

          <div className="flex items-end">
            <button
              type="submit"
              disabled={submitting || !supabase}
              className="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-emerald-500 px-4 py-2 text-sm font-bold text-slate-950 transition hover:bg-emerald-400 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {submitting ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Plus className="h-4 w-4" />
              )}
              <span>{submitting ? "Adding..." : "Add Stock"}</span>
            </button>
          </div>
        </form>
      </section>

      {/* Search & Filter Controls */}
      <section className="flex flex-col gap-3 rounded-xl border border-slate-800 bg-[#0f172a] p-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="relative flex-1 sm:max-w-sm">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-500" />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Filter by symbol, ISIN, or company..."
              aria-label="Filter watchlist stocks"
              className="w-full rounded-lg border border-slate-700/80 bg-[#070b14] py-2 pl-9 pr-8 text-sm text-white placeholder-slate-500 focus:border-emerald-500 focus:outline-none"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery("")}
                aria-label="Clear search"
                className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded p-0.5 text-slate-400 hover:text-white"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <span className="text-xs font-medium text-slate-400 tabular-nums">
            Showing {filteredRows.length} of {rows.length} stocks
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {FILTER_TABS.map((tab) => {
            const isSelected = activeFilter === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                onClick={() => setActiveFilter(tab.key)}
                className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                  isSelected
                    ? "bg-emerald-500/20 text-emerald-300 ring-1 ring-inset ring-emerald-500/40"
                    : "bg-[#070b14] text-slate-400 hover:bg-slate-800/70 hover:text-slate-200"
                }`}
              >
                <span>{tab.label}</span>
                <span
                  className={`rounded-full px-1.5 py-0.5 text-[10px] tabular-nums ${
                    isSelected
                      ? "bg-emerald-500/25 text-emerald-200"
                      : "bg-slate-800 text-slate-400"
                  }`}
                >
                  {filterCounts[tab.key]}
                </span>
              </button>
            );
          })}
        </div>
      </section>

      {/* Watchlist Table */}
      <section className="overflow-hidden rounded-xl border border-slate-800 bg-[#0f172a]">
        {loading ? (
          <div className="p-8 text-center text-sm text-slate-400">
            Loading watchlist...
          </div>
        ) : rows.length === 0 ? (
          <div className="p-8 text-center text-sm text-slate-400">
            Watchlist is empty. Add an NSE symbol &amp; ISIN above, or click Sync Nifty 200 to begin.
          </div>
        ) : filteredRows.length === 0 ? (
          <div className="flex flex-col items-center gap-2 p-8 text-center text-sm text-slate-400">
            <span>No stocks match the current search or filter.</span>
            <button
              type="button"
              onClick={() => {
                setSearchQuery("");
                setActiveFilter("ALL");
              }}
              className="rounded-lg border border-slate-700 bg-slate-800/60 px-3 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-800 hover:text-white"
            >
              Reset filters
            </button>
          </div>
        ) : (
          <div className="divide-y divide-slate-800/80">
            {filteredRows.map((row) => {
              const isMapped = Boolean(row.upstox_key && row.groww_symbol);
              const isBusy = busyId === row.id;

              return (
                <div
                  key={row.id}
                  className="flex flex-col gap-3 p-4 transition hover:bg-[#162036]/50 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-base font-bold text-white">
                        {row.symbol}
                      </span>
                      <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-300">
                        {row.isin}
                      </span>
                      {screenedSet.has(row.symbol.toUpperCase()) && (
                        <span className="inline-flex items-center rounded-full bg-sky-500/15 px-2 py-0.5 text-[11px] font-semibold text-sky-300 ring-1 ring-inset ring-sky-500/30">
                          Screened Today
                        </span>
                      )}
                      {isMapped ? (
                        <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] font-semibold text-emerald-300 ring-1 ring-inset ring-emerald-500/30">
                          <CheckCircle2 className="h-3 w-3" />
                          ISIN Synced
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-semibold text-amber-300 ring-1 ring-inset ring-amber-500/30">
                          <Clock className="h-3 w-3" />
                          Pending Sync
                        </span>
                      )}
                      {row.is_frozen && (
                        <span
                          title={row.freeze_reason || "Stock frozen"}
                          className="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2 py-0.5 text-[11px] font-semibold text-rose-300 ring-1 ring-inset ring-rose-500/35"
                        >
                          <ShieldAlert className="h-3 w-3" />
                          Frozen
                        </span>
                      )}
                      {row.is_asm_gsm && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-semibold text-amber-300 ring-1 ring-inset ring-amber-500/35">
                          <AlertTriangle className="h-3 w-3" />
                          ASM/GSM
                        </span>
                      )}
                    </div>

                    {row.is_frozen && row.freeze_reason && (
                      <p className="text-xs font-medium text-rose-300">
                        Freeze reason: {row.freeze_reason}
                      </p>
                    )}

                    {row.company_name && (
                      <p className="text-xs text-slate-400">
                        {row.company_name}
                      </p>
                    )}

                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[11px] text-slate-400">
                      <span>
                        Upstox:{" "}
                        <span
                          className={
                            row.upstox_key ? "text-slate-200" : "text-slate-500"
                          }
                        >
                          {row.upstox_key || "—"}
                        </span>
                      </span>
                      <span>
                        Groww:{" "}
                        <span
                          className={
                            row.groww_symbol
                              ? "text-slate-200"
                              : "text-slate-500"
                          }
                        >
                          {row.groww_symbol || "—"}
                        </span>
                      </span>
                      <span className="font-sans text-slate-500">
                        Updated {formatIstDateTime(row.updated_at)}
                      </span>
                    </div>
                  </div>

                  {/* Earnings Date + Active Switch + Delete */}
                  <div className="flex flex-wrap items-center justify-between gap-3 sm:justify-end">
                    <label className="inline-flex items-center gap-1.5 text-xs text-slate-400">
                      <Calendar className="h-3.5 w-3.5 text-slate-500" />
                      <span className="text-[11px] font-medium">Earnings:</span>
                      <input
                        type="date"
                        aria-label={`Next earnings date for ${row.symbol}`}
                        value={row.next_earnings_date ?? ""}
                        disabled={isBusy}
                        onChange={(e) =>
                          void handleUpdateEarningsDate(row, e.target.value)
                        }
                        className="rounded-md border border-slate-700/80 bg-[#070b14] px-2 py-1 text-xs text-slate-200 focus:border-emerald-500 focus:outline-none disabled:opacity-50 [color-scheme:dark]"
                      />
                      {row.next_earnings_date && (
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleUpdateEarningsDate(row, "")}
                          className="text-[11px] text-slate-400 hover:text-white disabled:opacity-50"
                          title="Clear earnings date"
                        >
                          Clear
                        </button>
                      )}
                    </label>

                    <label className="inline-flex cursor-pointer items-center gap-2.5">
                      <span className="text-xs font-medium text-slate-300">
                        {row.is_active ? "Active" : "Paused"}
                      </span>
                      <button
                        type="button"
                        role="switch"
                        aria-checked={row.is_active}
                        disabled={isBusy}
                        onClick={() => void handleToggleActive(row)}
                        className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition ${
                          row.is_active ? "bg-emerald-500" : "bg-slate-700"
                        } disabled:opacity-50`}
                      >
                        <span
                          className={`inline-block h-4 w-4 transform rounded-full bg-white transition ${
                            row.is_active ? "translate-x-6" : "translate-x-1"
                          }`}
                        />
                      </button>
                    </label>

                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => void handleDelete(row)}
                      title={`Remove ${row.symbol}`}
                      className="inline-flex items-center gap-1 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-xs font-medium text-rose-300 transition hover:bg-rose-500/20 disabled:opacity-50"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      <span className="sm:hidden">Remove</span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}
