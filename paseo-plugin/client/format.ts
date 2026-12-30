import type { PluginTheme } from "@getpaseo/plugin";
import {
  DEFAULT_TEMP_CRITICAL_C,
  DEFAULT_TEMP_WARN_C,
  type DeviceStatus,
  type GpuDevice,
  type GpuLease,
} from "../shared/schema";

export type Severity = "normal" | "warning" | "critical";

const GREEK_ALIASES: Record<string, string> = {
  alpha: "α",
  bravo: "β",
  beta: "β",
  charlie: "γ",
  gamma: "γ",
  delta: "δ",
};

/**
 * Compact label for the sidebar footer (typically 1-4 chars).
 * Examples:
 * - "RTX PRO 6000 Max-Q" -> "6000"
 * - "RTX 5090"           -> "5090"
 * - "DGX Spark (alpha)"  -> "α"
 * - "DGX Spark (bravo)"  -> "β"
 * - "NVIDIA H100 80GB"   -> "H100"
 */
export function shortDeviceLabel(device: Pick<GpuDevice, "id" | "name">): string {
  const name = device.name.trim();
  const id = device.id.trim();

  // "DGX Spark (alpha)" or id "spark-alpha" -> "α"
  const sparkParen = /\bspark\b.*\(([^)]+)\)/i.exec(name);
  if (sparkParen) {
    const tag = sparkParen[1].trim().toLowerCase();
    return GREEK_ALIASES[tag] ?? tag.slice(0, 4);
  }
  const sparkId = /^spark[-_]([a-z0-9]+)$/i.exec(id);
  if (sparkId) {
    const tag = sparkId[1].toLowerCase();
    return GREEK_ALIASES[tag] ?? tag.slice(0, 4);
  }

  // NVIDIA model numbers: "RTX PRO 6000 Max-Q" -> "6000", "RTX 5090" -> "5090", "H100" -> "H100"
  const workstationModel = /\b(?:rtx\s+pro|rtx|gtx|quadro)\s+(\d{4})\b/i.exec(name);
  if (workstationModel) {
    return workstationModel[1];
  }
  const datacenterModel = /\b([ABHL]\d{2,3}S?)\b/i.exec(name);
  if (datacenterModel) {
    return datacenterModel[1].toUpperCase();
  }
  const anyModelDigits = /\b(\d{4})\b/.exec(name);
  if (anyModelDigits) {
    return anyModelDigits[1];
  }

  // Fallback: compact id
  const cleaned = id.replace(/^(?:gpu|rtx|nvidia)[-_]?/i, "");
  return (cleaned || id || name).slice(0, 5);
}

export function deviceMemPercent(device: Pick<GpuDevice, "memUsedMb" | "memTotalMb">): number {
  if (device.memUsedMb === null || device.memTotalMb === null || device.memTotalMb <= 0) {
    return 0;
  }
  return Math.min(Math.max((device.memUsedMb / device.memTotalMb) * 100, 0), 100);
}

export interface MemSplit {
  /** Memory in use by anything but the idle service, as a percent of the total. */
  activePct: number;
  /** Memory held by the idle service, which the broker stops when a lease is granted. */
  idlePct: number;
  idleMb: number;
}

/** Splits used memory into real use and what the idle service holds, like the web dashboard. */
export function deviceMemSplit(
  device: Pick<GpuDevice, "memUsedMb" | "memTotalMb" | "processes">,
): MemSplit {
  const total = device.memTotalMb;
  const used = device.memUsedMb;
  if (used === null || total === null || total <= 0) {
    return { activePct: 0, idlePct: 0, idleMb: 0 };
  }
  const idleRaw = device.processes
    .filter((p) => p.idleService && p.memMb !== null)
    .reduce((sum, p) => sum + (p.memMb ?? 0), 0);
  const idleMb = Math.min(Math.max(used, 0), idleRaw);
  const activePct = Math.min(Math.max(((used - idleMb) / total) * 100, 0), 100);
  const idlePct = Math.min(100 - activePct, (idleMb / total) * 100);
  return { activePct, idlePct, idleMb };
}

export function percentSeverity(percent: number): Severity {
  if (percent >= 90) return "critical";
  if (percent >= 70) return "warning";
  return "normal";
}

export function severityColor(theme: PluginTheme, severity: Severity): string {
  if (severity === "critical") return theme.colors.statusDanger;
  if (severity === "warning") return theme.colors.statusWarning;
  return theme.colors.foregroundMuted;
}

/** How hot a GPU is running, against its configured thresholds. */
export function tempSeverity(
  tempC: number,
  thresholds: { tempWarnC: number; tempCriticalC: number } = {
    tempWarnC: DEFAULT_TEMP_WARN_C,
    tempCriticalC: DEFAULT_TEMP_CRITICAL_C,
  },
): Severity {
  if (tempC >= thresholds.tempCriticalC) return "critical";
  if (tempC >= thresholds.tempWarnC) return "warning";
  return "normal";
}

export function loadColor(theme: PluginTheme, percent: number): string {
  return severityColor(theme, percentSeverity(percent));
}

export function statusColor(theme: PluginTheme, status: DeviceStatus): string {
  switch (status) {
    case "free":
      return theme.colors.statusSuccess;
    case "leased":
    case "shared":
      return theme.colors.accent;
    case "unleased":
      return theme.colors.statusWarning;
    case "offline":
      return theme.colors.statusDanger;
  }
}

export function statusLabel(status: DeviceStatus): string {
  switch (status) {
    case "free":
      return "Free";
    case "leased":
      return "Leased";
    case "shared":
      return "Shared";
    case "unleased":
      return "Unleased";
    case "offline":
      return "Offline";
  }
}

/** "0%", "0.4%", "67%", "100%" — matches host-monitor's percent style. */
export function formatPercent(percent: number): string {
  const value = Math.min(Math.max(percent, 0), 100);
  if (value < 0.05) return "0%";
  if (value < 9.95) return `${value.toFixed(1)}%`;
  return `${Math.round(value)}%`;
}

/** Whole percent for tight footer slots: "0%", "67%", "100%". */
export function formatCompactPercent(percent: number): string {
  const value = Math.min(Math.max(percent, 0), 100);
  return `${Math.round(value)}%`;
}

export function formatMemMb(mb: number): string {
  if (mb >= 1024) {
    return `${(mb / 1024).toFixed(1)} GiB`;
  }
  return `${Math.round(mb)} MiB`;
}

export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total}s`;
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (days > 0) return hours > 0 ? `${days}d ${hours}h` : `${days}d`;
  if (hours > 0) return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
  return `${minutes}m`;
}

/**
 * Formats which GPU(s) a queued request can land on instead of showing raw host or tag selectors
 * like `ben-ai-server`.
 */
export function formatQueueTarget(
  item: Pick<GpuLease, "deviceSelector" | "matchingDevices" | "shared" | "memGb">,
  totalDevices: number,
): string {
  const matched = item.matchingDevices;
  let target: string;
  if (matched.length > 0) {
    target =
      totalDevices > 1 && matched.length >= totalDevices ? "any GPU" : matched.join(" / ");
  } else {
    target = item.deviceSelector?.trim() || "any";
  }
  if (item.shared && item.memGb !== null) {
    return `${target} · ${item.memGb} GB`;
  }
  return target;
}

/** Formats an epoch timestamp in seconds using 12-hour AM/PM time. */
export function formatClockTime(epochSeconds: number): string {
  const date = new Date(epochSeconds * 1000);
  let hours = date.getHours();
  const minutes = date.getMinutes();
  const suffix = hours >= 12 ? "PM" : "AM";
  hours = hours % 12 || 12;
  const mins = minutes < 10 ? `0${minutes}` : `${minutes}`;
  return `${hours}:${mins} ${suffix}`;
}
