/**
 * Pure UI helpers for pluggable TTS provider controls in SettingsPage.
 * Zero React/Tauri imports so it can be unit-tested directly under `node --test`.
 */

export type TtsProviderId = "builtin" | "piper" | "cosyvoice";

export interface TtsProviderInfo {
  name: string;
  available: boolean;
}

export const TTS_PROVIDER_IDS: readonly TtsProviderId[] = [
  "builtin",
  "piper",
  "cosyvoice",
];

const BASE_PROVIDER_LABELS: Record<TtsProviderId, string> = {
  builtin: "Built-in (Kokoro / SAPI5)",
  piper: "Piper (Local CLI)",
  cosyvoice: "CosyVoice (Local HTTP)",
};

const UNAVAILABLE_SUFFIXES: Record<TtsProviderId, string> = {
  builtin: " — Unavailable",
  piper: " — Not configured",
  cosyvoice: " — Server offline",
};

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1"]);
const DIGITS_RE = /^\d+$/;

export function normalizeTtsProvider(value: unknown): TtsProviderId {
  const norm = String(value ?? "").trim().toLowerCase();
  if (norm === "piper" || norm === "cosyvoice" || norm === "builtin") {
    return norm;
  }
  return "builtin";
}

export function formatProviderOptionLabel(
  providerId: TtsProviderId,
  providers: TtsProviderInfo[],
): string {
  const base = BASE_PROVIDER_LABELS[providerId];
  const match = Array.isArray(providers)
    ? providers.find(
        (p) => p && typeof p.name === "string" && p.name.trim().toLowerCase() === providerId,
      )
    : undefined;
  if (!match) return base;
  return match.available ? `${base} — Available` : `${base}${UNAVAILABLE_SUFFIXES[providerId]}`;
}

export function validateCosyVoiceConfig(
  host: string,
  portRaw: string | number,
): { ok: true; host: string; port: number } | { ok: false; error: string } {
  let normHost = String(host ?? "").trim().toLowerCase();
  if (normHost.startsWith("[") && normHost.endsWith("]")) {
    normHost = normHost.slice(1, -1);
  }
  if (!LOOPBACK_HOSTS.has(normHost)) {
    return {
      ok: false,
      error: "CosyVoice host must be loopback (127.0.0.1, localhost, or ::1).",
    };
  }

  let port: number;
  if (typeof portRaw === "number") {
    if (!Number.isInteger(portRaw)) {
      return { ok: false, error: "CosyVoice port must be an integer between 1 and 65535." };
    }
    port = portRaw;
  } else {
    const rawStr = String(portRaw ?? "").trim();
    if (!DIGITS_RE.test(rawStr)) {
      return { ok: false, error: "CosyVoice port must be an integer between 1 and 65535." };
    }
    port = Number(rawStr);
  }

  if (port < 1 || port > 65535) {
    return { ok: false, error: "CosyVoice port must be between 1 and 65535." };
  }

  return { ok: true, host: normHost, port };
}

export function formatSpeakTestStatus(
  res:
    | {
        duration_ms?: number;
        provider_used?: string;
        fallback_used?: boolean;
        detail?: string;
      }
    | null
    | undefined,
): string {
  const ms = Math.round(Number(res?.duration_ms) || 0);
  const provider =
    typeof res?.provider_used === "string" && res.provider_used.trim()
      ? res.provider_used.trim()
      : "builtin";
  const detail = typeof res?.detail === "string" ? res.detail.trim() : "";

  if (res?.fallback_used) {
    if (detail) {
      return `Test voice fell back to ${provider}: ${detail} (${ms} ms).`;
    }
    return `Test voice fell back to ${provider} (${ms} ms).`;
  }
  return `Test voice played via ${provider} (${ms} ms).`;
}
