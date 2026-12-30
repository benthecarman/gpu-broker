import type { PluginTimelineTransformerContribution } from "@getpaseo/plugin/client";
import { z } from "zod";
import { formatClockTime, formatDuration, formatMemMb } from "./format";

export const GPU_BROKER_TIMELINE_KIND = "gpu-broker-tool";
export const GPU_BROKER_TIMELINE_VERSION = 1;

export const gpuBrokerToolNameSchema = z.enum([
  "list_gpus",
  "request_gpu",
  "renew_gpu_lease",
  "release_gpu",
]);

export type GpuBrokerToolName = z.infer<typeof gpuBrokerToolNameSchema>;

const timelineDeviceSchema = z.object({
  id: z.string(),
  status: z.string(),
  detail: z.string(),
  memText: z.string().nullable(),
});

const timelineQueueItemSchema = z.object({
  position: z.number().nullable(),
  holder: z.string(),
  target: z.string(),
  purpose: z.string(),
});

const timelineLeaseSchema = z.object({
  id: z.string().nullable(),
  state: z.string().nullable(),
  device: z.string().nullable(),
  deviceSelector: z.string().nullable(),
  holder: z.string().nullable(),
  purpose: z.string().nullable(),
  host: z.string().nullable(),
  gpuUuid: z.string().nullable(),
  shared: z.boolean(),
  memGb: z.number().nullable(),
  minMemGb: z.number().nullable(),
  eta: z.number().nullable(),
  expiresAt: z.number().nullable(),
  ttlMinutes: z.number().nullable(),
  queuePosition: z.number().nullable(),
  endReason: z.string().nullable(),
});

export const gpuBrokerToolCallSchema = z.object({
  tool: gpuBrokerToolNameSchema,
  title: z.string(),
  status: z.enum(["running", "completed", "failed", "canceled"]),
  tone: z.enum(["normal", "accent", "warning", "danger"]),
  summary: z.string(),
  error: z.string().nullable(),
  devices: z.array(timelineDeviceSchema).optional(),
  queue: z.array(timelineQueueItemSchema).optional(),
  lease: timelineLeaseSchema.optional(),
});

export type GpuBrokerToolCallData = z.infer<typeof gpuBrokerToolCallSchema>;

type ToolCallTransformer = PluginTimelineTransformerContribution<"tool_call">["transform"];
type ToolCallItem = Parameters<ToolCallTransformer>[0]["item"];

const TOOL_TITLES: Record<GpuBrokerToolName, string> = {
  list_gpus: "List GPUs",
  request_gpu: "Request GPU",
  renew_gpu_lease: "Renew GPU Lease",
  release_gpu: "Release GPU",
};

const TOOL_NAME_RE =
  /^(?:mcp__gpu-broker__|mcp_gpu-broker_|gpu-broker[.:/])(list_gpus|request_gpu|renew_gpu_lease|release_gpu)$/;
const CALL_MCP_TOOL_CMD_RE = /^MCP Tool\s+(\S+)$/;

function parseToolName(raw: string): GpuBrokerToolName | null {
  const direct = gpuBrokerToolNameSchema.safeParse(raw);
  if (direct.success) return direct.data;
  const match = TOOL_NAME_RE.exec(raw);
  return match ? (match[1] as GpuBrokerToolName) : null;
}

export function identifyGpuBrokerTool(
  item: Pick<ToolCallItem, "name" | "mcp"> & { detail?: ToolCallItem["detail"] },
): GpuBrokerToolName | null {
  if (item.mcp?.server === "gpu-broker") {
    const parsed = gpuBrokerToolNameSchema.safeParse(item.mcp.tool);
    if (parsed.success) return parsed.data;
  }
  const trimmedName = item.name.trim();
  const match = TOOL_NAME_RE.exec(trimmedName);
  if (match) {
    return match[1] as GpuBrokerToolName;
  }
  if (trimmedName === "call_mcp_tool") {
    if (item.detail?.type === "shell") {
      const cmdMatch = CALL_MCP_TOOL_CMD_RE.exec(item.detail.command.trim());
      if (cmdMatch) return parseToolName(cmdMatch[1]);
    } else if (item.detail?.type === "unknown" && isRecord(item.detail.input)) {
      const serverName = asString(item.detail.input.ServerName);
      if (serverName && serverName !== "gpu-broker") return null;
      const toolName = asString(item.detail.input.ToolName);
      if (toolName) return parseToolName(toolName);
    }
  }
  return null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? value.trim() : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asBool(value: unknown): boolean {
  return value === true;
}

function extractTextFromBlocks(blocks: unknown[]): string | null {
  const parts: string[] = [];
  for (const block of blocks) {
    if (typeof block === "string") {
      parts.push(block);
    } else if (isRecord(block) && typeof block.text === "string") {
      parts.push(block.text);
    }
  }
  return parts.length > 0 ? parts.join("\n") : null;
}

export function extractOutputText(output: unknown): string | null {
  if (typeof output === "string") return output;
  if (Array.isArray(output)) return extractTextFromBlocks(output);
  if (isRecord(output)) {
    if (typeof output.text === "string") return output.text;
    if (typeof output.content === "string") return output.content;
    if (Array.isArray(output.content)) return extractTextFromBlocks(output.content);
    if (typeof output.message === "string") return output.message;
  }
  return null;
}

/** Parses the JSON payload appended after `\n\n` in gpu-broker MCP responses. */
export function parseTrailingJson(text: string): Record<string, unknown> | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const candidates: number[] = [];
  if (trimmed.startsWith("{")) candidates.push(0);
  const sep = trimmed.indexOf("\n\n{");
  if (sep >= 0) candidates.push(sep + 2);
  const lastSep = trimmed.lastIndexOf("\n\n{");
  if (lastSep >= 0 && lastSep !== sep) candidates.push(lastSep + 2);

  for (const start of candidates) {
    try {
      const parsed: unknown = JSON.parse(trimmed.slice(start));
      if (isRecord(parsed)) return parsed;
    } catch {
      // Try next candidate
    }
  }
  return null;
}

function formatGb(val: number): string {
  return Number.isInteger(val) ? String(val) : val.toFixed(1);
}

function firstLine(text: string): string {
  const line = text.trim().split(/\r?\n/, 1)[0]?.trim() ?? "";
  return line.length > 120 ? `${line.slice(0, 117)}...` : line;
}

function extractErrorText(item: ToolCallItem): string | null {
  if (item.status !== "failed") return null;
  const fromError = extractOutputText(item.error);
  if (fromError) return fromError;
  if (item.detail.type === "unknown" || item.detail.type === "shell") {
    const fromOut = extractOutputText(item.detail.output);
    if (fromOut) return fromOut;
  }
  return "Tool call failed";
}

function buildListGpusData(
  status: GpuBrokerToolCallData["status"],
  outputJson: Record<string, unknown> | null,
  error: string | null,
): GpuBrokerToolCallData {
  const title = TOOL_TITLES.list_gpus;
  if (status === "failed") {
    return {
      tool: "list_gpus",
      title,
      status,
      tone: "danger",
      summary: error ? firstLine(error) : "Failed",
      error,
    };
  }
  if (status === "running") {
    return {
      tool: "list_gpus",
      title,
      status,
      tone: "normal",
      summary: "Checking GPUs...",
      error: null,
    };
  }
  if (status === "canceled") {
    return {
      tool: "list_gpus",
      title,
      status,
      tone: "normal",
      summary: "Canceled",
      error: null,
    };
  }

  const rawDevices = Array.isArray(outputJson?.devices) ? outputJson.devices : [];
  const rawQueue = Array.isArray(outputJson?.queue) ? outputJson.queue : [];

  const counts = { leased: 0, shared: 0, free: 0, unleased: 0, offline: 0 };
  const devices: NonNullable<GpuBrokerToolCallData["devices"]> = [];

  for (const entry of rawDevices) {
    if (!isRecord(entry)) continue;
    const id = asString(entry.id) ?? asString(entry.name) ?? "gpu";
    const devStatus = asString(entry.status) ?? (entry.online === false ? "offline" : "free");
    if (devStatus in counts) {
      counts[devStatus as keyof typeof counts] += 1;
    }

    const leases = Array.isArray(entry.leases) ? entry.leases.filter(isRecord) : [];
    const idleService = isRecord(entry.idle_service) ? entry.idle_service : null;
    let detail = "";
    if (devStatus === "offline") {
      detail = asString(entry.error) ?? "offline";
    } else if (leases.length > 0) {
      detail = leases
        .map((l) => {
          const holder = asString(l.holder) ?? "leased";
          const eta = asNumber(l.eta);
          return eta ? `${holder} · ETA ${formatClockTime(eta)}` : holder;
        })
        .join(", ");
    } else if (idleService && asString(idleService.unit)) {
      const unit = asString(idleService.unit)!;
      const state = asString(idleService.state);
      detail = state ? `idle: ${unit} (${state})` : `idle: ${unit}`;
    } else if (entry.unleased === true) {
      detail = "unleased processes";
    }

    const memUsed = asNumber(entry.mem_used_mb);
    const memTotal = asNumber(entry.mem_total_mb);
    const memText =
      memUsed !== null && memTotal !== null
        ? `${formatMemMb(memUsed)} / ${formatMemMb(memTotal)}`
        : null;

    devices.push({ id, status: devStatus, detail, memText });
  }

  const queue: NonNullable<GpuBrokerToolCallData["queue"]> = [];
  for (const q of rawQueue) {
    if (!isRecord(q)) continue;
    const selector = asString(q.device_selector) ?? "any";
    const shared = asBool(q.shared);
    const memGb = asNumber(q.mem_gb);
    const target = shared && memGb !== null ? `${selector} · ${formatGb(memGb)} GB` : selector;
    queue.push({
      position: asNumber(q.queue_position),
      holder: asString(q.holder) ?? "unknown",
      target,
      purpose: asString(q.purpose) ?? "",
    });
  }

  const parts: string[] = [];
  const active = counts.leased + counts.shared;
  if (active > 0) parts.push(`${active} leased`);
  if (counts.free > 0) parts.push(`${counts.free} free`);
  if (counts.unleased > 0) parts.push(`${counts.unleased} unleased`);
  if (counts.offline > 0) parts.push(`${counts.offline} offline`);
  if (queue.length > 0) parts.push(`${queue.length} queued`);

  return {
    tool: "list_gpus",
    title,
    status,
    tone: "normal",
    summary: parts.length > 0 ? parts.join(" · ") : "No GPUs",
    error: null,
    devices: devices.length > 0 ? devices : undefined,
    queue: queue.length > 0 ? queue : undefined,
  };
}

function buildLeaseSnapshot(
  input: Record<string, unknown> | null,
  outputJson: Record<string, unknown> | null,
): NonNullable<GpuBrokerToolCallData["lease"]> {
  return {
    id: asString(outputJson?.id) ?? asString(input?.lease_id),
    state: asString(outputJson?.state),
    device: asString(outputJson?.device),
    deviceSelector: asString(outputJson?.device_selector) ?? asString(input?.device),
    holder: asString(outputJson?.holder) ?? asString(input?.holder),
    purpose: asString(outputJson?.purpose) ?? asString(input?.purpose),
    host: asString(outputJson?.host),
    gpuUuid: asString(outputJson?.gpu_uuid),
    shared: outputJson ? asBool(outputJson.shared) : asBool(input?.shared),
    memGb: asNumber(outputJson?.mem_gb) ?? asNumber(input?.mem_gb),
    minMemGb: asNumber(outputJson?.min_mem_gb) ?? asNumber(input?.min_mem_gb),
    eta: asNumber(outputJson?.eta),
    expiresAt: asNumber(outputJson?.expires_at),
    ttlMinutes: asNumber(outputJson?.ttl_minutes) ?? asNumber(input?.ttl_minutes),
    queuePosition: asNumber(outputJson?.queue_position),
    endReason: asString(outputJson?.end_reason),
  };
}

function buildLeaseToolData(
  tool: Exclude<GpuBrokerToolName, "list_gpus">,
  status: GpuBrokerToolCallData["status"],
  input: Record<string, unknown> | null,
  outputJson: Record<string, unknown> | null,
  error: string | null,
): GpuBrokerToolCallData {
  const title = TOOL_TITLES[tool];
  const lease = buildLeaseSnapshot(input, outputJson);

  if (status === "failed") {
    return {
      tool,
      title,
      status,
      tone: "danger",
      summary: error ? firstLine(error) : "Failed",
      error,
      lease,
    };
  }

  if (status === "canceled") {
    return {
      tool,
      title,
      status,
      tone: "normal",
      summary: "Canceled",
      error: null,
      lease,
    };
  }

  if (status === "running") {
    if (tool === "request_gpu") {
      const target = lease.deviceSelector ?? "any GPU";
      const bits = [target];
      if (lease.shared && lease.memGb !== null) bits.push(`${formatGb(lease.memGb)} GB shared`);
      else if (lease.minMemGb !== null && lease.minMemGb > 0) bits.push(`>= ${formatGb(lease.minMemGb)} GB`);
      return {
        tool,
        title,
        status,
        tone: "normal",
        summary: `Requesting ${bits.join(" · ")}...`,
        error: null,
        lease,
      };
    }
    if (tool === "renew_gpu_lease") {
      return {
        tool,
        title,
        status,
        tone: "normal",
        summary: lease.id ? `Renewing ${lease.id}...` : "Renewing...",
        error: null,
        lease,
      };
    }
    return {
      tool,
      title,
      status,
      tone: "normal",
      summary: lease.id ? `Releasing ${lease.id}...` : "Releasing...",
      error: null,
      lease,
    };
  }

  // Completed
  if (tool === "release_gpu") {
    const verb =
      lease.state === "cancelled"
        ? "Cancelled"
        : lease.state === "expired"
          ? "Expired"
          : "Released";
    const parts: string[] = [];
    if (lease.device) {
      parts.push(`${verb} ${lease.device}`);
      if (lease.id) parts.push(lease.id);
    } else if (lease.id) {
      parts.push(`${verb} ${lease.id}`);
    } else {
      parts.push(verb);
    }
    return {
      tool,
      title,
      status,
      tone: "normal",
      summary: parts.join(" · "),
      error: null,
      lease,
    };
  }

  if (lease.state === "active") {
    const parts: string[] = [lease.device ? `Active on ${lease.device}` : "Active"];
    if (lease.shared && lease.memGb !== null) parts.push(`${formatGb(lease.memGb)} GB shared`);
    if (lease.eta !== null) parts.push(`ETA ${formatClockTime(lease.eta)}`);
    else if (tool === "renew_gpu_lease" && lease.ttlMinutes !== null) {
      parts.push(`TTL ${formatDuration(lease.ttlMinutes * 60)}`);
    }
    if (lease.id) parts.push(lease.id);
    return {
      tool,
      title,
      status,
      tone: "accent",
      summary: parts.join(" · "),
      error: null,
      lease,
    };
  }

  if (lease.state === "waiting") {
    const pos = lease.queuePosition !== null ? `#${lease.queuePosition}` : "";
    const prefix = tool === "renew_gpu_lease" ? "Still queued" : "Queued";
    const target = lease.deviceSelector ?? "any GPU";
    const head = pos ? `${prefix} ${pos} for ${target}` : `${prefix} for ${target}`;
    const parts = [head];
    if (lease.shared && lease.memGb !== null) parts.push(`${formatGb(lease.memGb)} GB shared`);
    else if (lease.minMemGb !== null && lease.minMemGb > 0) {
      parts.push(`>= ${formatGb(lease.minMemGb)} GB`);
    }
    if (lease.id) parts.push(lease.id);
    return {
      tool,
      title,
      status,
      tone: "warning",
      summary: parts.join(" · "),
      error: null,
      lease,
    };
  }

  const fallbackParts: string[] = [];
  if (lease.state) fallbackParts.push(lease.state);
  if (lease.device) fallbackParts.push(lease.device);
  if (lease.id) fallbackParts.push(lease.id);
  return {
    tool,
    title,
    status,
    tone: "normal",
    summary: fallbackParts.join(" · ") || "Done",
    error: null,
    lease,
  };
}

export const transformGpuBrokerToolCall: ToolCallTransformer = ({ item }) => {
  const tool = identifyGpuBrokerTool(item);
  if (!tool) return;

  const rawInput =
    item.detail.type === "unknown" && isRecord(item.detail.input) ? item.detail.input : null;
  const input =
    item.name.trim() === "call_mcp_tool" && rawInput && isRecord(rawInput.Arguments)
      ? rawInput.Arguments
      : rawInput;
  const outputText =
    item.detail.type === "unknown" || item.detail.type === "shell"
      ? extractOutputText(item.detail.output)
      : null;
  const outputJson = outputText ? parseTrailingJson(outputText) : null;
  const error = extractErrorText(item);

  const data =
    tool === "list_gpus"
      ? buildListGpusData(item.status, outputJson, error)
      : buildLeaseToolData(tool, item.status, input, outputJson, error);

  return {
    items: [
      {
        type: "plugin",
        kind: GPU_BROKER_TIMELINE_KIND,
        version: GPU_BROKER_TIMELINE_VERSION,
        data,
      },
    ],
  };
};
