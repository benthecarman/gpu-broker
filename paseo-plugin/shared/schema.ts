import { defineRpc, defineSettings } from "@getpaseo/plugin";
import { z } from "zod";

export const footerMetricSchema = z.enum(["util", "memory"]);
export const deviceScopeSchema = z.enum(["all", "local"]);

export const gpuBrokerSettingsSchema = z.object({
  brokerUrl: z.string().default(""),
  dashboardUrl: z.string().default(""),
  footerMetric: footerMetricSchema.default("util"),
  deviceScope: deviceScopeSchema.default("all"),
  pollIntervalSec: z.number().int().min(2).max(60).default(3),
  /**
   * Give each Paseo agent its own gpu-broker MCP server that tells the broker which agent and
   * workspace is asking, so the popover can link leases back to them.
   */
  attributeAgents: z.boolean().default(true),
});

export type GpuBrokerSettings = z.infer<typeof gpuBrokerSettingsSchema>;

export const DEFAULT_GPU_BROKER_SETTINGS: GpuBrokerSettings = {
  brokerUrl: "",
  dashboardUrl: "",
  footerMetric: "util",
  deviceScope: "all",
  pollIntervalSec: 3,
  attributeAgents: true,
};

export const gpuBrokerSettings = defineSettings({
  id: "gpu-broker",
  scope: "host",
  version: 1,
  schema: gpuBrokerSettingsSchema,
});

/** The broker's defaults, for a broker that doesn't report a device's thresholds. */
export const DEFAULT_TEMP_WARN_C = 80;
export const DEFAULT_TEMP_CRITICAL_C = 90;

export const deviceStatusSchema = z.enum([
  "free",
  "leased",
  "shared",
  "unleased",
  "offline",
]);

export const gpuSampleSchema = z.object({
  at: z.number(),
  utilPct: z.number(),
  memPct: z.number(),
});

export const gpuProcessSchema = z.object({
  pid: z.number(),
  name: z.string(),
  label: z.string(),
  user: z.string().nullable(),
  memMb: z.number().nullable(),
  elapsedS: z.number().nullable(),
  cwd: z.string().nullable(),
  idleService: z.boolean(),
  beforeLease: z.boolean(),
});

export const gpuLeaseSchema = z.object({
  id: z.string(),
  holder: z.string(),
  purpose: z.string(),
  state: z.string(),
  device: z.string().nullable(),
  deviceSelector: z.string().nullable(),
  shared: z.boolean(),
  memGb: z.number().nullable(),
  minMemGb: z.number().nullable(),
  eta: z.number().nullable(),
  expiresAt: z.number().nullable(),
  expiresInS: z.number().nullable(),
  overdue: z.boolean(),
  createdAt: z.number().nullable(),
  grantedAt: z.number().nullable(),
  /** Broker device IDs that can satisfy a queued request (resolved before local scope filtering). */
  matchingDevices: z.array(z.string()).default([]),
  /** Set when a Paseo agent took the lease through the plugin's MCP server (or Paseo's env). */
  paseoAgentId: z.string().nullable(),
  paseoWorkspaceId: z.string().nullable(),
  cwd: z.string().nullable(),
});

export const gpuIdleServiceSchema = z.object({
  unit: z.string(),
  state: z.string(),
  startInS: z.number().nullable(),
  error: z.string().nullable(),
});

export const gpuDeviceSchema = z.object({
  id: z.string(),
  name: z.string(),
  host: z.string(),
  memoryGb: z.number(),
  tags: z.array(z.string()),
  online: z.boolean(),
  error: z.string().nullable(),
  lastSeen: z.number().nullable(),
  utilPct: z.number().nullable(),
  memUsedMb: z.number().nullable(),
  memTotalMb: z.number().nullable(),
  unifiedMemory: z.boolean(),
  tempC: z.number().nullable(),
  /** Temperatures colored as warm and as close to throttling, from the broker's device config. */
  tempWarnC: z.number(),
  tempCriticalC: z.number(),
  powerW: z.number().nullable(),
  status: deviceStatusSchema,
  unleased: z.boolean(),
  waiting: z.number(),
  sharedLeases: z.number(),
  reservedGb: z.number(),
  sharedRoomGb: z.number().nullable(),
  overReservedGb: z.number().nullable(),
  leases: z.array(gpuLeaseSchema),
  processes: z.array(gpuProcessSchema),
  idleService: gpuIdleServiceSchema.nullable(),
  history: z.array(gpuSampleSchema),
});

export const gpuBrokerStateRpc = defineRpc({
  name: "gpu.state",
  input: z.object({}),
  output: z.object({
    brokerUrl: z.string(),
    dashboardUrl: z.string(),
    hostname: z.string(),
    server: z.string().nullable(),
    now: z.number(),
    error: z.string().nullable(),
    footerMetric: footerMetricSchema,
    deviceScope: deviceScopeSchema,
    pollIntervalMs: z.number(),
    devices: z.array(gpuDeviceSchema),
    /** Total devices tracked by the broker before `deviceScope` filtering. */
    totalDevices: z.number().default(0),
    queue: z.array(gpuLeaseSchema),
  }),
});

/** Move a waiting request to the front of the queue. */
export const gpuBumpRpc = defineRpc({
  name: "gpu.bump",
  input: z.object({ id: z.string().regex(/^L-[0-9a-f]+$/) }),
  output: z.object({
    /** Why the request could not be moved, or null when it was. */
    error: z.string().nullable(),
    state: gpuBrokerStateRpc.output,
  }),
});

export type DeviceStatus = z.infer<typeof deviceStatusSchema>;
export type FooterMetric = z.infer<typeof footerMetricSchema>;
export type DeviceScope = z.infer<typeof deviceScopeSchema>;
export type GpuSample = z.infer<typeof gpuSampleSchema>;
export type GpuProcess = z.infer<typeof gpuProcessSchema>;
export type GpuLease = z.infer<typeof gpuLeaseSchema>;
export type GpuIdleService = z.infer<typeof gpuIdleServiceSchema>;
export type GpuDevice = z.infer<typeof gpuDeviceSchema>;
export type GpuBrokerState = z.infer<typeof gpuBrokerStateRpc.output>;
export type GpuBumpResult = z.infer<typeof gpuBumpRpc.output>;
