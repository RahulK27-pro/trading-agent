import type { ProductType, TradeType } from "@/lib/types";

const INR_FORMATTER = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const NUMBER_FORMATTER = new Intl.NumberFormat("en-IN", {
  maximumFractionDigits: 2,
});

const IST_TIME_FORMATTER = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

const IST_DATETIME_FORMATTER = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  day: "2-digit",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

/**
 * Formats a numeric value in Indian Rupees (e.g., ₹1,298.50).
 */
export function formatInr(value: number | string | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return "₹0.00";
  return INR_FORMATTER.format(num);
}

/**
 * Formats signed INR PnL with an explicit + prefix for gains.
 */
export function formatSignedInr(value: number | string | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return "₹0.00";
  if (num > 0) return `+${INR_FORMATTER.format(num)}`;
  return INR_FORMATTER.format(num);
}

/**
 * Formats plain quantities or metrics with Indian grouping.
 */
export function formatNumber(value: number | string | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return "0";
  return NUMBER_FORMATTER.format(num);
}

/**
 * Formats an ISO timestamp as HH:MM:SS IST.
 */
export function formatIstTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return `${IST_TIME_FORMATTER.format(date)} IST`;
}

/**
 * Formats an ISO timestamp as DD Mon, HH:MM:SS IST.
 */
export function formatIstDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return `${IST_DATETIME_FORMATTER.format(date)} IST`;
}

/**
 * Returns the UTC ISO string corresponding to 00:00:00 of the current IST day.
 */
export function getIstTodayStartIso(): string {
  const now = new Date();
  const istParts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);

  const year = istParts.find((p) => p.type === "year")?.value ?? "1970";
  const month = istParts.find((p) => p.type === "month")?.value ?? "01";
  const day = istParts.find((p) => p.type === "day")?.value ?? "01";

  return new Date(`${year}-${month}-${day}T00:00:00+05:30`).toISOString();
}

/**
 * Computes remaining seconds until `expiresAt`, clamped to >= 0.
 */
export function getRemainingSeconds(expiresAt: string, nowMs: number): number {
  const expiryMs = new Date(expiresAt).getTime();
  if (Number.isNaN(expiryMs)) return 0;
  return Math.max(0, Math.ceil((expiryMs - nowMs) / 1000));
}

/**
 * Extracts a human-readable error message from unknown values.
 */
export function getErrorMessage(error: unknown, fallback = "Unexpected error"): string {
  if (error instanceof Error && error.message) return error.message;
  if (typeof error === "string" && error.trim()) return error;
  return fallback;
}

/**
 * Resolves round-trip Groww fees using explicit value or Rulebook defaults (₹39.70 CNC / ₹13.20 MIS).
 */
export function resolveEstimatedFees(
  estimatedFees?: number | null,
  tradeType?: TradeType | null,
  productType?: ProductType | null
): number {
  if (estimatedFees !== undefined && estimatedFees !== null && Number.isFinite(Number(estimatedFees))) {
    return Number(estimatedFees);
  }
  const isSwing = tradeType === "SWING" || productType === "CNC";
  return isSwing ? 39.7 : 13.2;
}

/**
 * Computes net Risk:Reward after round-trip fees from entry/SL/target/qty.
 */
export function computeNetRiskReward(
  entryPrice: number,
  stopLoss: number,
  targetPrice: number,
  quantity: number,
  estimatedFees: number
): number | null {
  const risk = Math.abs(entryPrice - stopLoss) * quantity;
  if (!Number.isFinite(risk) || risk <= 0) return null;
  const reward = Math.abs(targetPrice - entryPrice) * quantity;
  return Math.max(0, (reward - estimatedFees) / risk);
}

/**
 * Computes targeted price move % and net rupee/capital profit % after estimated fees.
 */
export function computeTargetProfitStats(
  side: "BUY" | "SELL",
  entryPrice: number,
  targetPrice: number,
  quantity: number,
  estimatedFees: number
): {
  targetMovePct: number;
  grossProfit: number;
  netProfit: number;
  netCapitalPct: number;
} | null {
  if (!Number.isFinite(entryPrice) || !Number.isFinite(targetPrice) || entryPrice <= 0) {
    return null;
  }
  const directionalDiff =
    side === "BUY" ? targetPrice - entryPrice : entryPrice - targetPrice;
  const targetMovePct = (directionalDiff / entryPrice) * 100;
  const qty = Math.max(0, Number(quantity) || 0);
  const grossProfit = directionalDiff * qty;
  const netProfit = grossProfit - (Number(estimatedFees) || 0);
  const deployedCapital = entryPrice * qty;
  const netCapitalPct = deployedCapital > 0 ? (netProfit / deployedCapital) * 100 : 0;
  return {
    targetMovePct,
    grossProfit,
    netProfit,
    netCapitalPct,
  };
}
