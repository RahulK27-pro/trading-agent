import { createClient, type SupabaseClient } from "@supabase/supabase-js";

let cachedClient: SupabaseClient | null = null;

function isValidSupabaseUrl(url: string | undefined): url is string {
  if (!url) return false;
  const trimmed = url.trim();
  if (!trimmed || trimmed.includes("your-project.supabase.co")) return false;
  return trimmed.startsWith("https://") || trimmed.startsWith("http://");
}

function isValidAnonKey(key: string | undefined): key is string {
  if (!key) return false;
  const trimmed = key.trim();
  return Boolean(trimmed) && trimmed !== "your-supabase-anon-key";
}

/**
 * Returns whether public Supabase credentials are configured in the environment.
 */
export function isSupabaseConfigured(): boolean {
  return (
    isValidSupabaseUrl(process.env.NEXT_PUBLIC_SUPABASE_URL) &&
    isValidAnonKey(process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY)
  );
}

/**
 * Lazily creates and caches a browser Supabase client.
 * Returns `null` safely if env vars are missing (e.g., during static `next build`).
 */
export function getSupabaseClient(): SupabaseClient | null {
  if (cachedClient) return cachedClient;

  const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const anonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

  if (!isValidSupabaseUrl(url) || !isValidAnonKey(anonKey)) {
    return null;
  }

  cachedClient = createClient(url.trim(), anonKey.trim(), {
    realtime: {
      params: {
        eventsPerSecond: 10,
      },
    },
  });

  return cachedClient;
}
