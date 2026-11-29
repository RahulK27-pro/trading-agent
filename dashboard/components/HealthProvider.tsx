"use client";

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
} from "react";
import type { BackendHealth } from "@/lib/types";

interface HealthContextValue {
  health: BackendHealth;
  loading: boolean;
  refreshHealth: () => Promise<void>;
}

const DEFAULT_HEALTH: BackendHealth = {
  ok: false,
  offline: true,
};

const HealthContext = createContext<HealthContextValue>({
  health: DEFAULT_HEALTH,
  loading: true,
  refreshHealth: async () => {},
});

/**
 * Polls `/api/health` periodically and shares VPS status across Navbar and pages.
 */
export function HealthProvider({ children }: { children: React.ReactNode }) {
  const [health, setHealth] = useState<BackendHealth>(DEFAULT_HEALTH);
  const [loading, setLoading] = useState<boolean>(true);

  const refreshHealth = useCallback(async () => {
    try {
      const res = await fetch("/api/health", { cache: "no-store" });
      if (!res.ok) {
        setHealth({ ok: false, offline: true, error: `HTTP ${res.status}` });
        return;
      }
      const data = (await res.json()) as BackendHealth;
      setHealth(data);
    } catch {
      setHealth({ ok: false, offline: true, error: "Network error" });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshHealth();
    const interval = setInterval(() => {
      void refreshHealth();
    }, 15000);
    return () => clearInterval(interval);
  }, [refreshHealth]);

  return (
    <HealthContext.Provider value={{ health, loading, refreshHealth }}>
      {children}
    </HealthContext.Provider>
  );
}

export function useBackendHealth(): HealthContextValue {
  return useContext(HealthContext);
}
