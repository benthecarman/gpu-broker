import { readFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  DEFAULT_GPU_BROKER_SETTINGS,
  DEFAULT_TEMP_CRITICAL_C,
  DEFAULT_TEMP_WARN_C,
  type DeviceStatus,
  type GpuBrokerSettings,
  type GpuBrokerState,
  type GpuBumpResult,
  type GpuDevice,
  type GpuIdleService,
  type GpuLease,
  type GpuProcess,
  type GpuSample,
} from "../shared/schema";

export const LOCAL_DEFAULT_URL = "http://127.0.0.1:7878";
const HISTORY_LENGTH = 60;
const REQUEST_TIMEOUT_MS = 4000;
// Moving a request can grant it, and the broker may stop an idle service before it answers.
const BUMP_TIMEOUT_MS = 30_000;
// Matches gpu-broker's default shared_headroom_gb.
const DEFAULT_HEADROOM_GB = 2;

export interface ParsedBrokerConfig {
  clientUrl: string | null;
  serverBind: string | null;
  serverPort: number | null;
  allowedHosts: string[];
}

interface RawProcess {
  pid?: unknown;
  name?: unknown;
  label?: unknown;
  user?: unknown;
  mem_mb?: unknown;
  elapsed_s?: unknown;
  cwd?: unknown;
  idle_service?: unknown;
  before_lease?: unknown;
}

interface RawLease {
  id?: unknown;
  holder?: unknown;
  purpose?: unknown;
  state?: unknown;
  device?: unknown;
  device_selector?: unknown;
  shared?: unknown;
  mem_gb?: unknown;
  min_mem_gb?: unknown;
  eta?: unknown;
  expires_at?: unknown;
  expires_in_s?: unknown;
  overdue?: unknown;
  created_at?: unknown;
  granted_at?: unknown;
  paseo_agent_id?: unknown;
  paseo_workspace_id?: unknown;
  cwd?: unknown;
}

interface RawIdleService {
  unit?: unknown;
  state?: unknown;
  start_in_s?: unknown;
  error?: unknown;
}

interface RawDevice {
  id?: unknown;
  name?: unknown;
  host?: unknown;
  memory_gb?: unknown;
  tags?: unknown;
  online?: unknown;
  error?: unknown;
  last_seen?: unknown;
  util_pct?: unknown;
  mem_used_mb?: unknown;
  mem_total_mb?: unknown;
  unified_memory?: unknown;
  temp_c?: unknown;
  temp_warn_c?: unknown;
  temp_critical_c?: unknown;
  power_w?: unknown;
  status?: unknown;
  unleased?: unknown;
  waiting?: unknown;
  shared_leases?: unknown;
  reserved_gb?: unknown;
  shared_room_gb?: unknown;
  over_reserved_gb?: unknown;
  leases?: unknown;
  processes?: unknown;
  idle_service?: unknown;
}

interface RawBrokerState {
  now?: unknown;
  server?: unknown;
  public_url?: unknown;
  devices?: unknown;
  queue?: unknown;
}

function stripInlineComment(line: string): string {
  let inSingle = false;
  let inDouble = false;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (ch === "'" && !inDouble) {
      inSingle = !inSingle;
    } else if (ch === '"' && !inSingle && line[i - 1] !== "\\") {
      inDouble = !inDouble;
    } else if (ch === "#" && !inSingle && !inDouble) {
      return line.slice(0, i);
    }
  }
  return line;
}

function parseTomlString(raw: string): string | null {
  const trimmed = raw.trim();
  if (trimmed.startsWith('"') && trimmed.endsWith('"') && trimmed.length >= 2) {
    return trimmed.slice(1, -1).replace(/\\"/g, '"').replace(/\\\\/g, "\\");
  }
  if (trimmed.startsWith("'") && trimmed.endsWith("'") && trimmed.length >= 2) {
    return trimmed.slice(1, -1);
  }
  return null;
}

function parseTomlStringArray(raw: string): string[] {
  const trimmed = raw.trim();
  if (!trimmed.startsWith("[") || !trimmed.endsWith("]")) return [];
  const inner = trimmed.slice(1, -1);
  const results: string[] = [];
  const regex = /"((?:[^"\\]|\\.)*)"|'([^']*)'/g;
  let match: RegExpExecArray | null;
  while ((match = regex.exec(inner)) !== null) {
    if (match[1] !== undefined) {
      results.push(match[1].replace(/\\"/g, '"').replace(/\\\\/g, "\\"));
    } else if (match[2] !== undefined) {
      results.push(match[2]);
    }
  }
  return results;
}

/** Lightweight reader for ~/.config/gpu-broker/config.toml (client/server sections only). */
export function parseBrokerConfigToml(content: string): ParsedBrokerConfig {
  const result: ParsedBrokerConfig = {
    clientUrl: null,
    serverBind: null,
    serverPort: null,
    allowedHosts: [],
  };

  let section = "";
  for (const rawLine of content.split(/\r?\n/)) {
    const line = stripInlineComment(rawLine).trim();
    if (!line) continue;
    const sectionMatch = /^\[+([^\]]+)\]+$/.exec(line);
    if (sectionMatch) {
      section = sectionMatch[1].trim();
      continue;
    }
    const eqIndex = line.indexOf("=");
    if (eqIndex < 0) continue;
    const key = line.slice(0, eqIndex).trim();
    const val = line.slice(eqIndex + 1).trim();

    if (section === "client" && key === "url") {
      result.clientUrl = parseTomlString(val);
    } else if (section === "server") {
      if (key === "bind") {
        const str = parseTomlString(val);
        if (str) {
          result.serverBind = str;
        } else {
          const arr = parseTomlStringArray(val);
          if (arr.length > 0) result.serverBind = arr[0];
        }
      } else if (key === "port") {
        const num = Number(val);
        if (Number.isInteger(num) && num > 0 && num <= 65535) {
          result.serverPort = num;
        }
      } else if (key === "allowed_hosts") {
        result.allowedHosts = parseTomlStringArray(val);
      }
    }
  }

  return result;
}

export function readLocalBrokerConfig(
  configPath = path.join(os.homedir(), ".config", "gpu-broker", "config.toml"),
): ParsedBrokerConfig | null {
  try {
    return parseBrokerConfigToml(readFileSync(configPath, "utf8"));
  } catch {
    return null;
  }
}

export function normalizeUrl(url: string): string {
  return url.trim().replace(/\/+$/, "");
}

function isLoopbackUrl(url: string): boolean {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "[::1]";
  } catch {
    return false;
  }
}

function formatHostForUrl(addr: string): string {
  return addr.includes(":") && !addr.startsWith("[") ? `[${addr}]` : addr;
}

export function resolveBrokerUrls(
  settings: Pick<GpuBrokerSettings, "brokerUrl" | "dashboardUrl">,
  env: Record<string, string | undefined> = process.env,
  localConfig: ParsedBrokerConfig | null = readLocalBrokerConfig(),
): { candidates: string[]; dashboardUrl: string } {
  const explicitBroker = normalizeUrl(settings.brokerUrl);
  const envBroker = normalizeUrl(env.GPU_BROKER_URL ?? "");

  const candidates: string[] = [];
  const pushUnique = (url: string | null) => {
    if (!url) return;
    const clean = normalizeUrl(url);
    if (clean && !candidates.includes(clean)) candidates.push(clean);
  };

  if (explicitBroker) {
    pushUnique(explicitBroker);
  } else if (envBroker) {
    pushUnique(envBroker);
  } else {
    if (localConfig?.clientUrl) {
      pushUnique(localConfig.clientUrl);
    }
    if (localConfig?.serverBind && localConfig.serverBind !== "tailscale") {
      const port = localConfig.serverPort ?? 7878;
      pushUnique(`http://${formatHostForUrl(localConfig.serverBind)}:${port}`);
    }
    pushUnique(LOCAL_DEFAULT_URL);
  }

  const explicitDashboard = normalizeUrl(settings.dashboardUrl);
  let dashboardUrl = explicitDashboard;
  if (!dashboardUrl) {
    const primary = candidates[0] ?? LOCAL_DEFAULT_URL;
    if (!isLoopbackUrl(primary)) {
      dashboardUrl = primary;
    } else {
      const publicHost = localConfig?.allowedHosts.find(
        (h) => !["localhost", "127.0.0.1", "::1"].includes(h.toLowerCase()),
      );
      dashboardUrl = publicHost ? `https://${publicHost}` : primary;
    }
  }

  return { candidates, dashboardUrl };
}

function asString(v: unknown, fallback = ""): string {
  return typeof v === "string" ? v : fallback;
}

function asNullableString(v: unknown): string | null {
  return typeof v === "string" ? v : null;
}

function asNumber(v: unknown, fallback = 0): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback;
}

function asNullableNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function asBool(v: unknown, fallback = false): boolean {
  return typeof v === "boolean" ? v : fallback;
}

function asStatus(v: unknown, online: boolean): DeviceStatus {
  if (v === "free" || v === "leased" || v === "shared" || v === "unleased" || v === "offline") {
    return v;
  }
  return online ? "free" : "offline";
}

function normalizeLease(raw: RawLease): GpuLease {
  return {
    id: asString(raw.id),
    holder: asString(raw.holder, "unknown"),
    purpose: asString(raw.purpose),
    state: asString(raw.state),
    device: asNullableString(raw.device),
    deviceSelector: asNullableString(raw.device_selector),
    shared: asBool(raw.shared),
    memGb: asNullableNumber(raw.mem_gb),
    minMemGb: asNullableNumber(raw.min_mem_gb),
    eta: asNullableNumber(raw.eta),
    expiresAt: asNullableNumber(raw.expires_at),
    expiresInS: asNullableNumber(raw.expires_in_s),
    overdue: asBool(raw.overdue),
    createdAt: asNullableNumber(raw.created_at),
    grantedAt: asNullableNumber(raw.granted_at),
    matchingDevices: [],
    paseoAgentId: asNullableString(raw.paseo_agent_id) || null,
    paseoWorkspaceId: asNullableString(raw.paseo_workspace_id) || null,
    cwd: asNullableString(raw.cwd) || null,
  };
}

function normalizeProcess(raw: RawProcess): GpuProcess {
  return {
    pid: asNumber(raw.pid),
    name: asString(raw.name),
    label: asString(raw.label) || asString(raw.name) || `pid:${asNumber(raw.pid)}`,
    user: asNullableString(raw.user),
    memMb: asNullableNumber(raw.mem_mb),
    elapsedS: asNullableNumber(raw.elapsed_s),
    cwd: asNullableString(raw.cwd),
    idleService: asBool(raw.idle_service),
    beforeLease: asBool(raw.before_lease),
  };
}

function normalizeIdleService(raw: unknown): GpuIdleService | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as RawIdleService;
  const unit = asString(obj.unit);
  if (!unit) return null;
  return {
    unit,
    state: asString(obj.state, "unknown"),
    startInS: asNullableNumber(obj.start_in_s),
    error: asNullableString(obj.error),
  };
}

function computeMemPct(usedMb: number | null, totalMb: number | null): number {
  if (usedMb === null || totalMb === null || totalMb <= 0) return 0;
  return Math.min(Math.max((usedMb / totalMb) * 100, 0), 100);
}

/** Device IDs that satisfy a queued request's selector and memory requirement. */
export function matchingQueueDevices(
  lease: Pick<GpuLease, "deviceSelector" | "minMemGb" | "shared" | "memGb">,
  devices: readonly Pick<GpuDevice, "id" | "host" | "memoryGb" | "tags">[],
): string[] {
  const selector = (lease.deviceSelector ?? "any").trim() || "any";
  const tokens = selector
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);
  const anyToken = tokens.length === 0 || tokens.includes("any");
  const bySelector = devices.filter(
    (d) => anyToken || tokens.some((t) => t === d.id || t === d.host || d.tags.includes(t)),
  );
  if (bySelector.length === 0) return [];

  const minMem = lease.minMemGb ?? 0;
  const needWithHeadroom = lease.shared
    ? Math.max(minMem, (lease.memGb ?? 0) + DEFAULT_HEADROOM_GB)
    : minMem;
  const withHeadroom = bySelector.filter((d) => d.memoryGb + 1e-9 >= needWithHeadroom);
  if (withHeadroom.length > 0 || !lease.shared) {
    return withHeadroom.map((d) => d.id);
  }
  // Fall back without default headroom if the broker was configured with a smaller headroom.
  const minShared = Math.max(minMem, lease.memGb ?? 0);
  return bySelector.filter((d) => d.memoryGb + 1e-9 >= minShared).map((d) => d.id);
}

export function normalizeBrokerState(
  raw: RawBrokerState,
  historyByDevice: Map<string, GpuSample[]>,
): { now: number; server: string | null; devices: GpuDevice[]; queue: GpuLease[] } {
  const now = asNumber(raw.now, Date.now() / 1000);
  const server = asNullableString(raw.server);
  const rawDevices = Array.isArray(raw.devices) ? (raw.devices as RawDevice[]) : [];
  const rawQueue = Array.isArray(raw.queue) ? (raw.queue as RawLease[]) : [];

  const devices: GpuDevice[] = rawDevices.map((d) => {
    const id = asString(d.id);
    const online = asBool(d.online, false);
    const utilPct = asNullableNumber(d.util_pct);
    const memUsedMb = asNullableNumber(d.mem_used_mb);
    const memTotalMb = asNullableNumber(d.mem_total_mb);

    let history = historyByDevice.get(id);
    if (!history) {
      history = [];
      historyByDevice.set(id, history);
    }
    if (online && utilPct !== null) {
      const memPct = computeMemPct(memUsedMb, memTotalMb);
      history.push({ at: now, utilPct, memPct });
      if (history.length > HISTORY_LENGTH) {
        history.splice(0, history.length - HISTORY_LENGTH);
      }
    }

    const tags = Array.isArray(d.tags) ? d.tags.filter((t): t is string => typeof t === "string") : [];
    const leases = Array.isArray(d.leases) ? (d.leases as RawLease[]).map(normalizeLease) : [];
    const processes = Array.isArray(d.processes)
      ? (d.processes as RawProcess[]).map(normalizeProcess)
      : [];

    return {
      id,
      name: asString(d.name, id),
      host: asString(d.host),
      memoryGb: asNumber(d.memory_gb),
      tags,
      online,
      error: asNullableString(d.error),
      lastSeen: asNullableNumber(d.last_seen),
      utilPct,
      memUsedMb,
      memTotalMb,
      unifiedMemory: asBool(d.unified_memory),
      tempC: asNullableNumber(d.temp_c),
      // A broker that predates per-device thresholds sends none.
      tempWarnC: asNumber(d.temp_warn_c, DEFAULT_TEMP_WARN_C),
      tempCriticalC: asNumber(d.temp_critical_c, DEFAULT_TEMP_CRITICAL_C),
      powerW: asNullableNumber(d.power_w),
      status: asStatus(d.status, online),
      unleased: asBool(d.unleased),
      waiting: asNumber(d.waiting),
      sharedLeases: asNumber(d.shared_leases),
      reservedGb: asNumber(d.reserved_gb),
      sharedRoomGb: asNullableNumber(d.shared_room_gb),
      overReservedGb: asNullableNumber(d.over_reserved_gb),
      leases,
      processes,
      idleService: normalizeIdleService(d.idle_service),
      history: [...history],
    };
  });

  const queue = rawQueue.map((rawLease) => {
    const normalized = normalizeLease(rawLease);
    return {
      ...normalized,
      matchingDevices: matchingQueueDevices(normalized, devices),
    };
  });
  return { now, server, devices, queue };
}

export interface BrokerPoller {
  read(): Promise<GpuBrokerState>;
  /** Move a waiting request to the front of the queue, then poll again. */
  bump(id: string): Promise<GpuBumpResult>;
  /** The broker URL the last poll reached, or null when the broker is unreachable. */
  reachableUrl(): string | null;
  settings(): GpuBrokerSettings;
  updateSettings(next: GpuBrokerSettings): void;
  stop(): void;
}

export function startBrokerPoller(
  initialSettings: GpuBrokerSettings = DEFAULT_GPU_BROKER_SETTINGS,
  fetchImpl: typeof fetch = fetch,
): BrokerPoller {
  const hostname = os.hostname();
  let settings = initialSettings;
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let inFlight: Promise<void> | null = null;
  let lastWorkingUrl: string | null = null;
  const historyByDevice = new Map<string, GpuSample[]>();

  let latest: GpuBrokerState = buildEmptyState();

  function buildEmptyState(): GpuBrokerState {
    const resolved = resolveBrokerUrls(settings);
    return {
      brokerUrl: lastWorkingUrl ?? resolved.candidates[0] ?? LOCAL_DEFAULT_URL,
      dashboardUrl: resolved.dashboardUrl,
      hostname,
      server: null,
      now: Date.now() / 1000,
      error: null,
      footerMetric: settings.footerMetric,
      deviceScope: settings.deviceScope,
      pollIntervalMs: settings.pollIntervalSec * 1000,
      devices: [],
      totalDevices: 0,
      queue: [],
    };
  }

  function applyScope(devices: GpuDevice[]): GpuDevice[] {
    if (settings.deviceScope !== "local") return devices;
    const hostLower = hostname.toLowerCase();
    return devices.filter(
      (d) => d.host.toLowerCase() === hostLower || d.tags.some((t) => t.toLowerCase() === "local"),
    );
  }

  async function fetchFromUrl(url: string): Promise<RawBrokerState> {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    try {
      const response = await fetchImpl(`${url}/api/state`, {
        method: "GET",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status} from ${url}`);
      }
      return (await response.json()) as RawBrokerState;
    } finally {
      clearTimeout(timeout);
    }
  }

  async function pollOnce(): Promise<void> {
    if (inFlight) return inFlight;
    inFlight = (async () => {
      const resolved = resolveBrokerUrls(settings);
      const urls = [...resolved.candidates];
      if (lastWorkingUrl && urls.includes(lastWorkingUrl)) {
        urls.splice(urls.indexOf(lastWorkingUrl), 1);
        urls.unshift(lastWorkingUrl);
      }

      let lastError = "Unable to reach gpu-broker";
      for (const url of urls) {
        try {
          const raw = await fetchFromUrl(url);
          lastWorkingUrl = url;
          const normalized = normalizeBrokerState(raw, historyByDevice);
          const daemonPublicUrl = asNullableString(raw.public_url);
          const dashboardUrl =
            normalizeUrl(settings.dashboardUrl) ||
            (daemonPublicUrl ? normalizeUrl(daemonPublicUrl) : "") ||
            resolved.dashboardUrl;
          latest = {
            brokerUrl: url,
            dashboardUrl,
            hostname,
            server: normalized.server,
            now: normalized.now,
            error: null,
            footerMetric: settings.footerMetric,
            deviceScope: settings.deviceScope,
            pollIntervalMs: settings.pollIntervalSec * 1000,
            devices: applyScope(normalized.devices),
            totalDevices: normalized.devices.length,
            queue: normalized.queue,
          };
          return;
        } catch (err) {
          lastError = err instanceof Error ? err.message : String(err);
        }
      }

      latest = {
        ...latest,
        brokerUrl: urls[0] ?? LOCAL_DEFAULT_URL,
        dashboardUrl: resolved.dashboardUrl,
        now: Date.now() / 1000,
        error: lastError,
        footerMetric: settings.footerMetric,
        deviceScope: settings.deviceScope,
        pollIntervalMs: settings.pollIntervalSec * 1000,
      };
    })().finally(() => {
      inFlight = null;
    });
    return inFlight;
  }

  /** Ask the broker to move a request; returns why it could not, or null. */
  async function postBump(url: string, id: string): Promise<string | null> {
    try {
      const response = await fetchImpl(`${url}/api/leases/${id}/bump`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        signal: AbortSignal.timeout(BUMP_TIMEOUT_MS),
      });
      if (response.ok) return null;
      const body = (await response.json().catch(() => null)) as { error?: unknown } | null;
      const message = asString(body?.error, `HTTP ${response.status} from ${url}`);
      return message.startsWith("no route for")
        ? "This gpu-broker is too old to move requests. Update it first."
        : message;
    } catch (err) {
      return err instanceof Error ? err.message : String(err);
    }
  }

  function reachableUrl(): string | null {
    return latest.error === null && lastWorkingUrl ? lastWorkingUrl : null;
  }

  function scheduleNext(): void {
    if (stopped) return;
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      void pollOnce().finally(scheduleNext);
    }, settings.pollIntervalSec * 1000);
    timer.unref?.();
  }

  let initialPoll: Promise<void> | null = pollOnce().finally(scheduleNext);

  return {
    async read() {
      if (initialPoll) {
        await initialPoll;
        initialPoll = null;
      }
      return latest;
    },
    async bump(id: string) {
      const url = reachableUrl();
      if (!url) return { error: latest.error ?? "gpu-broker is unreachable", state: latest };
      const error = await postBump(url, id);
      // A poll already under way may have read the queue before the move.
      if (inFlight) await inFlight;
      await pollOnce();
      return { error, state: latest };
    },
    reachableUrl,
    settings() {
      return settings;
    },
    updateSettings(next: GpuBrokerSettings) {
      const urlChanged =
        normalizeUrl(next.brokerUrl) !== normalizeUrl(settings.brokerUrl) ||
        normalizeUrl(next.dashboardUrl) !== normalizeUrl(settings.dashboardUrl);
      settings = next;
      if (urlChanged) {
        lastWorkingUrl = null;
      }
      latest = {
        ...latest,
        footerMetric: settings.footerMetric,
        deviceScope: settings.deviceScope,
        pollIntervalMs: settings.pollIntervalSec * 1000,
      };
      if (!stopped) {
        void pollOnce().finally(scheduleNext);
      }
    },
    stop() {
      stopped = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
    },
  };
}
