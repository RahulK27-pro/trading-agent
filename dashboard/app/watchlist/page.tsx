"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  Loader2,
  Plus,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { formatIstDateTime, getErrorMessage } from "@/lib/format";
import { getSupabaseClient } from "@/lib/supabase";
import type { WatchlistRow } from "@/lib/types";

const ISIN_REGEX = /^[A-Z]{2}[A-Z0-9]{9}[0-9]$/;

export default function WatchlistPage() {
  const supabase = useMemo(() => getSupabaseClient(), []);

  const [rows, setRows] = useState<WatchlistRow[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const [symbol, setSymbol] = useState("");
  const [isin, setIsin] = useState("");
  const [companyName, setCompanyName] = useState("");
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

  const activeCount = rows.filter((r) => r.is_active).length;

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

        <div className="flex items-center gap-3">
          <span className="rounded-full border border-slate-800 bg-[#0f172a] px-3 py-1 text-xs font-semibold text-slate-300 tabular-nums">
            {activeCount} Active / {rows.length} Total
          </span>
          <button
            type="button"
            onClick={() => void fetchWatchlist()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-[#0f172a] px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-700 hover:text-white"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            <span>Refresh</span>
          </button>
        </div>
      </div>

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
          className="grid grid-cols-1 gap-3 sm:grid-cols-4"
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

      {/* Watchlist Table */}
      <section className="overflow-hidden rounded-xl border border-slate-800 bg-[#0f172a]">
        {loading ? (
          <div className="p-8 text-center text-sm text-slate-400">
            Loading watchlist...
          </div>
        ) : rows.length === 0 ? (
          <div className="p-8 text-center text-sm text-slate-400">
            Watchlist is empty. Add an NSE symbol &amp; ISIN above to begin.
          </div>
        ) : (
          <div className="divide-y divide-slate-800/80">
            {rows.map((row) => {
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
                    </div>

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

                  {/* Active Switch + Delete */}
                  <div className="flex items-center justify-between gap-4 sm:justify-end">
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
