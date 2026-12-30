import type { PluginTheme } from "@getpaseo/plugin";
import {
  openExternalUrl,
  useAgent,
  useAgents,
  useRpc,
  useWorkspace,
  useWorkspaces,
  type AgentRef,
  type PluginPopoverProps,
  type PluginSidebarItemProps,
  type WorkspaceRef,
} from "@getpaseo/plugin/client";
import { Icon, ScrollView, useToast } from "@getpaseo/plugin/client/ui";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Pressable, Text, View, type PressableStateCallbackType, type ViewStyle } from "react-native";
import {
  gpuBrokerStateRpc,
  gpuBumpRpc,
  type FooterMetric,
  type GpuBrokerState,
  type GpuDevice,
  type GpuLease,
  type GpuProcess,
} from "../shared/schema";
import {
  deviceMemPercent,
  deviceMemSplit,
  formatClockTime,
  formatCompactPercent,
  formatDuration,
  formatMemMb,
  formatPercent,
  formatQueueTarget,
  loadColor,
  percentSeverity,
  severityColor,
  shortDeviceLabel,
  tempSeverity,
  statusColor,
  statusLabel,
  type Severity,
} from "./format";
import { deviceIcon, GPU_ICON, MOVE_TO_FRONT_ICON } from "./icons";
import {
  buildAgentLink,
  buildWorkspaceLink,
  leaseLinksWorkspace,
  matchesLeaseHolder,
  matchesLeaseWorkspace,
  matchesProcessWorkspace,
} from "./workspace-link";

// Matches host-monitor's footer geometry so both rows align cleanly.
const ICON_SIZE = 14;
const FONT_SIZE = 12;
const SMALL_FONT_SIZE = 11;
const METER_HEIGHT = 5;
const MICRO_BAR_HEIGHT = 2;
const MIN_FILL_WIDTH = 2;
// How strongly the idle service's reclaimable memory shows next to real use.
const IDLE_FILL_OPACITY = 0.35;

const STATE_QUERY_KEY = ["gpu-broker-state"];

export function useGpuBrokerState() {
  const getState = useRpc(gpuBrokerStateRpc);
  return useQuery({
    queryKey: STATE_QUERY_KEY,
    queryFn: () => getState({}),
    refetchInterval: (query) => query.state.data?.pollIntervalMs ?? 3000,
  });
}

function Meter({
  theme,
  percent,
  idlePercent = 0,
  severity,
  color,
  height,
  style,
}: {
  theme: PluginTheme;
  percent: number;
  /** Reclaimable idle-service memory, drawn faded after the main fill. */
  idlePercent?: number;
  severity?: Severity;
  color?: string;
  height: number;
  style?: ViewStyle;
}) {
  const clamped = Math.min(Math.max(percent, 0), 100);
  const idle = Math.min(Math.max(idlePercent, 0), 100 - clamped);
  const fill = color ?? severityColor(theme, severity ?? percentSeverity(clamped));
  return (
    <View
      style={[
        {
          flexDirection: "row",
          height,
          borderRadius: height / 2,
          borderWidth: 1,
          borderColor: theme.colors.border,
          overflow: "hidden",
          backgroundColor: theme.colors.surface2,
        },
        style,
      ]}
    >
      <View
        style={{
          height: "100%",
          width: `${clamped}%`,
          minWidth: clamped > 0 ? MIN_FILL_WIDTH : 0,
          backgroundColor: fill,
        }}
      />
      <IdleFill theme={theme} percent={idle} />
    </View>
  );
}

/** The idle service's share of a memory bar: faded, since a lease frees it. */
function IdleFill({ theme, percent }: { theme: PluginTheme; percent: number }) {
  if (percent <= 0.2) return null;
  return (
    <View
      style={{
        height: "100%",
        width: `${percent}%`,
        backgroundColor: theme.colors.statusSuccess,
        opacity: IDLE_FILL_OPACITY,
      }}
    />
  );
}

function Sparkline({
  values,
  color,
  height,
}: {
  values: readonly number[];
  color: string;
  height: number;
}) {
  return (
    <View style={{ flexDirection: "row", alignItems: "flex-end", height, gap: 1 }}>
      {values.map((value, index) => (
        <View
          key={index}
          style={{
            flex: 1,
            height: Math.max(1, (Math.min(Math.max(value, 0), 100) / 100) * height),
            backgroundColor: color,
            opacity: 0.65,
          }}
        />
      ))}
    </View>
  );
}

function triggerStyle(theme: PluginTheme) {
  return ({ hovered }: PressableStateCallbackType & { hovered?: boolean }) => ({
    width: "100%" as const,
    flexDirection: "row" as const,
    alignItems: "center" as const,
    overflow: "hidden" as const,
    minHeight: 28,
    paddingVertical: 4,
    paddingHorizontal: 8,
    borderRadius: 8,
    backgroundColor: hovered ? theme.colors.surface2 : undefined,
  });
}

function describeState(data: GpuBrokerState): string {
  if (data.devices.length === 0) {
    return data.error ? `GPU broker offline: ${data.error}` : "GPU broker: no GPUs configured";
  }
  const parts = data.devices.map((d) => {
    const label = shortDeviceLabel(d);
    if (!d.online) return `${label} offline`;
    const util = d.utilPct !== null ? formatCompactPercent(d.utilPct) : "n/a";
    const mem = formatCompactPercent(deviceMemSplit(d).activePct);
    return `${label} ${statusLabel(d.status).toLowerCase()} ${util} compute ${mem} memory`;
  });
  if (data.queue.length > 0) {
    parts.push(`${data.queue.length} queued`);
  }
  return `GPUs: ${parts.join(", ")}`;
}

function footerIconColor(theme: PluginTheme, device: GpuDevice): string {
  switch (device.status) {
    case "leased":
    case "shared":
      return theme.colors.accent;
    case "unleased":
      return theme.colors.statusWarning;
    case "offline":
      return theme.colors.statusDanger;
    case "free":
      return theme.colors.foregroundMuted;
  }
}

function FooterGpuChip({
  theme,
  device,
  metric,
}: {
  theme: PluginTheme;
  device: GpuDevice;
  metric: FooterMetric;
}) {
  const icon = deviceIcon(device);
  const iconColor = footerIconColor(theme, device);
  const utilPct = device.utilPct ?? 0;
  // The footer counts only memory the idle service won't give back; its share is drawn faded.
  const mem = deviceMemSplit(device);
  const primaryPct = metric === "memory" ? mem.activePct : utilPct;
  const secondaryPct = metric === "memory" ? utilPct : mem.activePct;
  const secondaryIdlePct = device.online && metric !== "memory" ? mem.idlePct : 0;

  const primarySeverity = percentSeverity(primaryPct);
  const valueColor = !device.online
    ? theme.colors.statusDanger
    : primarySeverity !== "normal"
      ? severityColor(theme, primarySeverity)
      : theme.colors.foreground;

  const secondarySeverity = percentSeverity(secondaryPct);
  const barColor = !device.online
    ? theme.colors.statusDanger
    : secondarySeverity !== "normal"
      ? severityColor(theme, secondarySeverity)
      : device.status === "leased" || device.status === "shared"
        ? theme.colors.accent
        : theme.colors.foregroundMuted;

  return (
    <View style={{ flexGrow: 1, flexShrink: 1, flexBasis: 0, minWidth: 48, gap: 2 }}>
      <View
        style={{
          flexDirection: "row",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 4,
        }}
      >
        <Icon icon={icon} size={ICON_SIZE} color={iconColor} />
        <Text
          numberOfLines={1}
          style={{
            color: valueColor,
            fontSize: FONT_SIZE,
            fontVariant: ["tabular-nums"],
            textAlign: "right",
          }}
        >
          {device.online ? formatPercent(primaryPct) : "off"}
        </Text>
      </View>
      <View
        style={{
          flexDirection: "row",
          height: MICRO_BAR_HEIGHT,
          borderRadius: 1,
          backgroundColor: theme.colors.surface2,
          overflow: "hidden",
        }}
      >
        <View
          style={{
            height: "100%",
            width: `${device.online ? Math.min(Math.max(secondaryPct, 0), 100) : 0}%`,
            minWidth: device.online && secondaryPct > 0 ? MIN_FILL_WIDTH : 0,
            backgroundColor: barColor,
            opacity: secondarySeverity === "normal" ? 0.75 : 1,
          }}
        />
        <IdleFill theme={theme} percent={secondaryIdlePct} />
      </View>
    </View>
  );
}

export function GpuStatusItem({ theme, openPopover }: PluginSidebarItemProps) {
  const { data } = useGpuBrokerState();

  if (!data) return null;

  const hasDevices = data.devices.length > 0;

  return (
    <Pressable
      accessibilityRole="button"
      accessibilityLabel={describeState(data)}
      onPress={() => openPopover(GpuPopover)}
      style={triggerStyle(theme)}
    >
      {hasDevices ? (
        <View
          style={{
            flex: 1,
            minWidth: 0,
            flexDirection: "row",
            flexWrap: "wrap",
            alignItems: "center",
            columnGap: 10,
            rowGap: 4,
          }}
        >
          {data.devices.map((device) => (
            <FooterGpuChip
              key={device.id}
              theme={theme}
              device={device}
              metric={data.footerMetric}
            />
          ))}
          {data.queue.length > 0 ? (
            <View
              style={{
                flexShrink: 0,
                paddingHorizontal: 4,
                paddingVertical: 1,
                borderRadius: 4,
                backgroundColor: theme.colors.surface2,
              }}
            >
              <Text
                style={{
                  color: theme.colors.statusWarning,
                  fontSize: SMALL_FONT_SIZE - 1,
                  fontVariant: ["tabular-nums"],
                }}
              >
                +{data.queue.length}
              </Text>
            </View>
          ) : null}
        </View>
      ) : (
        <View style={{ flex: 1, minWidth: 0, flexDirection: "row", alignItems: "center", gap: 6 }}>
          <Icon
            icon={GPU_ICON}
            size={ICON_SIZE}
            color={data.error ? theme.colors.statusDanger : theme.colors.foregroundMuted}
          />
          <Text
            numberOfLines={1}
            style={{
              color: data.error ? theme.colors.statusDanger : theme.colors.foregroundMuted,
              fontSize: FONT_SIZE,
            }}
          >
            {data.error ? "GPU broker offline" : "No GPUs"}
          </Text>
        </View>
      )}
    </Pressable>
  );
}

function StatusPill({ theme, status }: { theme: PluginTheme; status: GpuDevice["status"] }) {
  const color = statusColor(theme, status);
  return (
    <View
      style={{
        flexDirection: "row",
        alignItems: "center",
        gap: 4,
        paddingHorizontal: 6,
        paddingVertical: 2,
        borderRadius: 999,
        borderWidth: 1,
        borderColor: theme.colors.border,
        backgroundColor: theme.colors.surface2,
      }}
    >
      <View style={{ width: 6, height: 6, borderRadius: 999, backgroundColor: color }} />
      <Text style={{ color: theme.colors.foreground, fontSize: SMALL_FONT_SIZE - 1 }}>
        {statusLabel(status)}
      </Text>
    </View>
  );
}

function LeaseSummary({
  theme,
  lease,
  onNavigate,
}: {
  theme: PluginTheme;
  lease: GpuLease;
  onNavigate: () => void;
}) {
  const target = useLeaseTarget(lease);
  const metaParts: string[] = [];
  if (lease.shared && lease.memGb !== null) {
    metaParts.push(`shared ${lease.memGb} GB`);
  }
  if (lease.overdue) {
    metaParts.push("Past ETA");
  } else if (lease.eta !== null) {
    metaParts.push(`ETA ${formatClockTime(lease.eta)}`);
  }
  if (lease.expiresInS !== null && lease.expiresInS > 0) {
    metaParts.push(`TTL ${formatDuration(lease.expiresInS)}`);
  }

  return (
    <View
      style={{
        gap: 2,
        paddingHorizontal: 8,
        paddingVertical: 6,
        borderRadius: 6,
        backgroundColor: theme.colors.surface2,
      }}
    >
      <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
        <Text
          numberOfLines={1}
          style={{
            flex: 1,
            color: theme.colors.foreground,
            fontSize: SMALL_FONT_SIZE,
            fontWeight: "600",
          }}
        >
          {lease.holder}
        </Text>
        {metaParts.length > 0 ? (
          <Text
            numberOfLines={1}
            style={{
              color: lease.overdue ? theme.colors.statusWarning : theme.colors.foregroundMuted,
              fontSize: SMALL_FONT_SIZE - 1,
              fontVariant: ["tabular-nums"],
            }}
          >
            {metaParts.join(" · ")}
          </Text>
        ) : null}
      </View>
      {lease.purpose ? (
        <Text
          numberOfLines={2}
          style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE }}
        >
          {lease.purpose}
        </Text>
      ) : null}
      {target ? <TargetLink theme={theme} target={target} onNavigate={onNavigate} /> : null}
    </View>
  );
}

/** Where a lease's link goes: the agent that took it, in its workspace, when Paseo knows them. */
interface LeaseTarget {
  agent: AgentRef | null;
  workspace: WorkspaceRef | null;
}

function byDirectoryDepth(a: { directory: string }, b: { directory: string }): number {
  return b.directory.length - a.directory.length;
}

function useLeaseTarget(lease: GpuLease): LeaseTarget | null {
  const agents = useAgents({
    where: (agent) => lease.paseoAgentId !== null && agent.id === lease.paseoAgentId,
  });
  // The deepest directory is the most specific workspace holding the lease's cwd.
  const attributed = useWorkspaces({
    where: (ws) => matchesLeaseWorkspace(lease, ws),
    orderBy: byDirectoryDepth,
  });
  const byHolder = useWorkspaces({ where: (ws) => matchesLeaseHolder(lease, ws) });
  const agent = agents[0] ?? null;
  const workspace = attributed[0] ?? (byHolder.length === 1 ? byHolder[0] : null);
  return agent || workspace ? { agent, workspace } : null;
}

function TargetLink({
  theme,
  target,
  onNavigate,
}: {
  theme: PluginTheme;
  target: LeaseTarget;
  onNavigate: () => void;
}) {
  return target.workspace ? (
    <WorkspaceTargetLink
      theme={theme}
      workspaceRef={target.workspace}
      agentRef={target.agent}
      onNavigate={onNavigate}
    />
  ) : target.agent ? (
    <AgentTargetLink
      theme={theme}
      agentRef={target.agent}
      onNavigate={onNavigate}
    />
  ) : null;
}

function WorkspaceTargetLink({
  theme,
  workspaceRef,
  agentRef,
  onNavigate,
}: {
  theme: PluginTheme;
  workspaceRef: WorkspaceRef;
  agentRef: AgentRef | null;
  onNavigate: () => void;
}) {
  const workspace = useWorkspace(workspaceRef);
  if (!workspace) return null;
  const title = workspace.title?.trim() || workspace.name;
  return (
    <LinkRow
      theme={theme}
      text={title}
      accessibilityLabel={`Open workspace ${title}`}
      url={
        agentRef
          ? buildAgentLink(agentRef.hostId, agentRef.id)
          : buildWorkspaceLink(workspace.hostId, workspace.id)
      }
      tags={[]}
      onNavigate={onNavigate}
    />
  );
}

function AgentTargetLink({
  theme,
  agentRef,
  onNavigate,
}: {
  theme: PluginTheme;
  agentRef: AgentRef;
  onNavigate: () => void;
}) {
  const agent = useAgent(agentRef);
  const title = agent?.title?.trim() || "Paseo agent";
  return (
    <LinkRow
      theme={theme}
      text={title}
      accessibilityLabel={`Open agent ${title}`}
      url={buildAgentLink(agentRef.hostId, agentRef.id)}
      tags={[]}
      onNavigate={onNavigate}
    />
  );
}

function LinkRow({
  theme,
  text,
  accessibilityLabel,
  url,
  tags,
  onNavigate,
}: {
  theme: PluginTheme;
  text: string;
  accessibilityLabel: string;
  url: string | null;
  tags: readonly string[];
  onNavigate: () => void;
}) {
  return (
    <Pressable
      accessibilityRole="link"
      accessibilityLabel={accessibilityLabel}
      onPress={() => {
        if (!url) return;
        void openExternalUrl(url);
        onNavigate();
      }}
      style={({ hovered }: PressableStateCallbackType & { hovered?: boolean }) => ({
        flexDirection: "row",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 6,
        paddingHorizontal: 4,
        paddingVertical: 2,
        marginHorizontal: -4,
        borderRadius: 4,
        backgroundColor: hovered ? theme.colors.surface2 : undefined,
      })}
    >
      <View style={{ flex: 1, minWidth: 0, flexDirection: "row", alignItems: "center", gap: 3 }}>
        <Text
          numberOfLines={1}
          ellipsizeMode="middle"
          style={{
            flexShrink: 1,
            color: theme.colors.accent,
            fontSize: SMALL_FONT_SIZE - 1,
          }}
        >
          {text}
        </Text>
        <Icon name="ArrowUpRight" size={10} color={theme.colors.accent} />
      </View>
      {tags.length > 0 ? (
        <Text
          numberOfLines={1}
          style={{
            color: theme.colors.foregroundMuted,
            fontSize: SMALL_FONT_SIZE - 1,
            fontVariant: ["tabular-nums"],
          }}
        >
          {tags.join(" · ")}
        </Text>
      ) : null}
    </Pressable>
  );
}

function WorkspaceProcessRow({
  theme,
  proc,
  workspaceRef,
  leases,
  tags,
  onNavigate,
}: {
  theme: PluginTheme;
  proc: GpuProcess;
  workspaceRef: WorkspaceRef;
  leases: readonly GpuLease[];
  tags: readonly string[];
  onNavigate: () => void;
}) {
  const workspace = useWorkspace(workspaceRef);
  const displayName = workspace?.title?.trim() || workspace?.name || proc.label;
  // The lease card above already links to this workspace and the VRAM bar shows the memory, so
  // the row would add nothing.
  if (workspace !== null && leaseLinksWorkspace(leases, workspace)) {
    return null;
  }

  return (
    <LinkRow
      theme={theme}
      text={displayName}
      accessibilityLabel={`Open workspace ${displayName}`}
      url={workspace ? buildWorkspaceLink(workspace.hostId, workspace.id) : null}
      tags={tags}
      onNavigate={onNavigate}
    />
  );
}

function PlainProcessRow({
  theme,
  proc,
  tags,
}: {
  theme: PluginTheme;
  proc: GpuProcess;
  tags: readonly string[];
}) {
  return (
    <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
      <Text
        numberOfLines={1}
        ellipsizeMode="middle"
        style={{
          flex: 1,
          color: proc.idleService ? theme.colors.foregroundMuted : theme.colors.foreground,
          fontSize: SMALL_FONT_SIZE - 1,
        }}
      >
        {proc.label}
      </Text>
      {tags.length > 0 ? (
        <Text
          numberOfLines={1}
          style={{
            color: theme.colors.foregroundMuted,
            fontSize: SMALL_FONT_SIZE - 1,
            fontVariant: ["tabular-nums"],
          }}
        >
          {tags.join(" · ")}
        </Text>
      ) : null}
    </View>
  );
}

function ProcessRow({
  theme,
  proc,
  leases,
  onNavigate,
}: {
  theme: PluginTheme;
  proc: GpuProcess;
  leases: readonly GpuLease[];
  onNavigate: () => void;
}) {
  const matchedWorkspaces = useWorkspaces({
    where: (ws) => matchesProcessWorkspace(proc, ws),
    orderBy: byDirectoryDepth,
  });

  const tags: string[] = [];
  if (proc.memMb !== null) tags.push(formatMemMb(proc.memMb));
  if (proc.elapsedS !== null) tags.push(formatDuration(proc.elapsedS));
  if (proc.idleService) tags.push("idle");

  if (matchedWorkspaces.length > 0) {
    return (
      <WorkspaceProcessRow
        theme={theme}
        proc={proc}
        workspaceRef={matchedWorkspaces[0]}
        leases={leases}
        tags={tags}
        onNavigate={onNavigate}
      />
    );
  }

  return <PlainProcessRow theme={theme} proc={proc} tags={tags} />;
}

function DeviceCard({
  theme,
  device,
  localHost,
  onNavigate,
}: {
  theme: PluginTheme;
  device: GpuDevice;
  localHost: string;
  onNavigate: () => void;
}) {
  const utilPct = device.utilPct ?? 0;
  const memPct = deviceMemPercent(device);
  const mem = deviceMemSplit(device);
  const showHost = device.host && device.host.toLowerCase() !== localHost.toLowerCase();

  // The temperature is colored by how close the GPU is to throttling; the rest stays muted.
  const specParts: { text: string; color?: string }[] = [];
  if (showHost) specParts.push({ text: device.host });
  if (device.tempC !== null) {
    specParts.push({
      text: `${Math.round(device.tempC)}°C`,
      color: severityColor(theme, tempSeverity(device.tempC, device)),
    });
  }
  if (device.powerW !== null) specParts.push({ text: `${Math.round(device.powerW)}W` });
  if (device.unifiedMemory) specParts.push({ text: "unified" });

  const memLabel = device.unifiedMemory ? "RAM" : "VRAM";
  const memText =
    device.memUsedMb !== null && device.memTotalMb !== null
      ? `${formatMemMb(device.memUsedMb)} / ${formatMemMb(device.memTotalMb)}`
      : `${device.memoryGb} GB`;

  return (
    <View
      style={{
        gap: 6,
        padding: 10,
        borderRadius: 8,
        borderWidth: 1,
        borderColor: theme.colors.border,
        backgroundColor: theme.colors.surface0,
      }}
    >
      <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
        <View style={{ flex: 1, minWidth: 0, gap: 1 }}>
          <View style={{ flexDirection: "row", alignItems: "center", gap: 5 }}>
            <Icon icon={deviceIcon(device)} size={ICON_SIZE - 1} color={footerIconColor(theme, device)} />
            <Text
              numberOfLines={1}
              style={{
                flex: 1,
                color: theme.colors.foreground,
                fontSize: FONT_SIZE,
                fontWeight: "600",
              }}
            >
              {device.name}
            </Text>
          </View>
          {specParts.length > 0 ? (
            <Text
              numberOfLines={1}
              style={{
                color: theme.colors.foregroundMuted,
                fontSize: SMALL_FONT_SIZE - 1,
                fontVariant: ["tabular-nums"],
              }}
            >
              {specParts.map((part, i) => (
                <Text key={part.text} style={part.color ? { color: part.color } : undefined}>
                  {i > 0 ? " · " : ""}
                  {part.text}
                </Text>
              ))}
            </Text>
          ) : null}
        </View>
        <StatusPill theme={theme} status={device.status} />
      </View>

      {!device.online ? (
        <Text style={{ color: theme.colors.statusDanger, fontSize: SMALL_FONT_SIZE }}>
          {device.error ?? "Device offline"}
        </Text>
      ) : (
        <>
          <View style={{ gap: 3 }}>
            <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between" }}>
              <Text style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE }}>
                Compute
              </Text>
              <Text
                style={{
                  color: utilPct >= 70 ? loadColor(theme, utilPct) : theme.colors.foreground,
                  fontSize: SMALL_FONT_SIZE,
                  fontVariant: ["tabular-nums"],
                }}
              >
                {device.utilPct !== null ? formatPercent(device.utilPct) : "N/A"}
              </Text>
            </View>
            {device.history.length >= 2 ? (
              <Sparkline
                values={device.history.map((s) => s.utilPct)}
                color={
                  utilPct >= 70
                    ? loadColor(theme, utilPct)
                    : device.status === "leased" || device.status === "shared"
                      ? theme.colors.accent
                      : theme.colors.foregroundMuted
                }
                height={14}
              />
            ) : (
              <Meter theme={theme} percent={utilPct} height={METER_HEIGHT} />
            )}
          </View>

          <View style={{ gap: 3 }}>
            <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
              <Text
                numberOfLines={1}
                style={{ flex: 1, color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE }}
              >
                {memLabel} · {memText}
              </Text>
              <Text
                style={{
                  color:
                    mem.activePct >= 70 ? loadColor(theme, mem.activePct) : theme.colors.foreground,
                  fontSize: SMALL_FONT_SIZE,
                  fontVariant: ["tabular-nums"],
                }}
              >
                {formatPercent(memPct)}
              </Text>
            </View>
            <Meter
              theme={theme}
              percent={mem.activePct}
              idlePercent={mem.idlePct}
              height={METER_HEIGHT}
            />
            {mem.idleMb > 50 ? (
              <Text style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE - 1 }}>
                {formatMemMb(mem.idleMb)} reclaimable from{" "}
                {device.idleService?.unit ?? "idle service"}
              </Text>
            ) : null}
            {device.sharedLeases > 0 && device.sharedRoomGb !== null ? (
              <Text style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE - 1 }}>
                {device.sharedLeases} shared lease{device.sharedLeases === 1 ? "" : "s"} ·{" "}
                {device.sharedRoomGb.toFixed(1)} GB room left
              </Text>
            ) : null}
            {device.overReservedGb !== null ? (
              <Text style={{ color: theme.colors.statusWarning, fontSize: SMALL_FONT_SIZE - 1 }}>
                Using {device.overReservedGb.toFixed(1)} GB over shared reservation
              </Text>
            ) : null}
          </View>
        </>
      )}

      {device.leases.length > 0 ? (
        <View style={{ gap: 4 }}>
          {device.leases.map((lease) => (
            <LeaseSummary key={lease.id} theme={theme} lease={lease} onNavigate={onNavigate} />
          ))}
        </View>
      ) : null}

      {device.processes.length > 0 ? (
        <View style={{ gap: 3 }}>
          {device.processes.slice(0, 4).map((proc) => (
            <ProcessRow
              key={`${proc.pid}-${proc.label}`}
              theme={theme}
              proc={proc}
              leases={device.leases}
              onNavigate={onNavigate}
            />
          ))}
          {device.processes.length > 4 ? (
            <Text style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE - 1 }}>
              +{device.processes.length - 4} more processes
            </Text>
          ) : null}
        </View>
      ) : null}

      {device.idleService &&
      device.leases.length === 0 &&
      (device.idleService.state !== "stopped" ||
        device.idleService.startInS !== null ||
        device.idleService.error !== null) ? (
        <Text
          numberOfLines={1}
          style={{
            color: device.idleService.error ? theme.colors.statusWarning : theme.colors.foregroundMuted,
            fontSize: SMALL_FONT_SIZE - 1,
          }}
        >
          {device.idleService.unit} ·{" "}
          {device.idleService.error
            ? device.idleService.error
            : device.idleService.startInS !== null
              ? `starts in ${formatDuration(device.idleService.startInS)}`
              : device.idleService.state}
        </Text>
      ) : null}
    </View>
  );
}

/** One waiting request, with a button to move it to the front unless it is there already. */
function QueueRow({
  theme,
  item,
  totalDevices,
  first,
}: {
  theme: PluginTheme;
  item: GpuLease;
  totalDevices: number;
  first: boolean;
}) {
  const bump = useRpc(gpuBumpRpc);
  const queryClient = useQueryClient();
  const toast = useToast();
  const [moving, setMoving] = useState(false);

  const moveToFront = async () => {
    setMoving(true);
    try {
      const { error, state } = await bump({ id: item.id });
      // A poll the popover already started could overwrite this with the old order.
      await queryClient.cancelQueries({ queryKey: STATE_QUERY_KEY });
      queryClient.setQueryData(STATE_QUERY_KEY, state);
      if (error) toast.error(error);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not move the request");
    } finally {
      setMoving(false);
    }
  };

  const target = formatQueueTarget(item, totalDevices);

  return (
    <View style={{ flexDirection: "row", alignItems: "center", gap: 8 }}>
      <View style={{ flex: 1, minWidth: 0, gap: 1 }}>
        <View
          style={{
            flexDirection: "row",
            flexWrap: "wrap",
            alignItems: "baseline",
            justifyContent: "space-between",
            columnGap: 6,
            rowGap: 1,
          }}
        >
          <Text
            numberOfLines={1}
            style={{
              maxWidth: "100%",
              color: theme.colors.foreground,
              fontSize: SMALL_FONT_SIZE,
            }}
          >
            {item.holder}
          </Text>
          <Text
            numberOfLines={1}
            style={{
              flexShrink: 1,
              color: theme.colors.foregroundMuted,
              fontSize: SMALL_FONT_SIZE - 1,
            }}
          >
            {target}
          </Text>
        </View>
        {item.purpose ? (
          <Text
            numberOfLines={1}
            style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE - 1 }}
          >
            {item.purpose}
          </Text>
        ) : null}
      </View>
      {first ? null : (
        <Pressable
          accessibilityRole="button"
          accessibilityLabel={`Move ${item.holder}'s request to the front of the queue`}
          disabled={moving}
          hitSlop={6}
          onPress={() => {
            void moveToFront();
          }}
          style={({ hovered }: PressableStateCallbackType & { hovered?: boolean }) => ({
            flexShrink: 0,
            padding: 4,
            borderRadius: 6,
            backgroundColor: hovered ? theme.colors.surface2 : undefined,
            opacity: moving ? 0.5 : 1,
          })}
        >
          <Icon icon={MOVE_TO_FRONT_ICON} size={ICON_SIZE} color={theme.colors.foregroundMuted} />
        </Pressable>
      )}
    </View>
  );
}

function fleetSubtitle(data: GpuBrokerState): string {
  const counts = { leased: 0, shared: 0, free: 0, unleased: 0, offline: 0 };
  for (const d of data.devices) {
    counts[d.status] += 1;
  }
  const parts: string[] = [];
  const active = counts.leased + counts.shared;
  if (active > 0) parts.push(`${active} leased`);
  if (counts.free > 0) parts.push(`${counts.free} free`);
  if (counts.unleased > 0) parts.push(`${counts.unleased} unleased`);
  if (counts.offline > 0) parts.push(`${counts.offline} offline`);
  if (data.queue.length > 0) parts.push(`${data.queue.length} queued`);
  return parts.length > 0 ? parts.join(" · ") : "No devices";
}

function GpuPopover({ theme, layout, close }: PluginPopoverProps) {
  const { data } = useGpuBrokerState();
  const padding = layout.compact ? 16 : 12;
  // Paseo hands popovers a raw bounded canvas (at most 440 px tall on desktop, 80% in compact
  // sheets). Both the root and the ScrollView need `flex: 1` (not `flexGrow: 0`) so compact
  // sheets treat the scroller as flexible and never clip overflowing cards at the bottom, and
  // keeping ScrollView mounted while loading avoids compact-sheet lazy-reveal sizing issues.
  const rootStyle: ViewStyle = {
    flex: 1,
    minHeight: 0,
    minWidth: layout.compact ? undefined : 300,
    maxWidth: layout.compact ? undefined : 360,
    backgroundColor: theme.colors.surface1,
  };

  return (
    <View style={rootStyle}>
      {data ? (
        <View
          style={{
            flexShrink: 0,
            flexDirection: "row",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 8,
            paddingHorizontal: padding,
            paddingTop: padding,
            paddingBottom: 10,
          }}
        >
          <View style={{ flex: 1, minWidth: 0, gap: 2 }}>
            <View style={{ flexDirection: "row", alignItems: "center", gap: 6 }}>
              <Icon icon={GPU_ICON} size={ICON_SIZE} color={theme.colors.foregroundMuted} />
              <Text style={{ color: theme.colors.foreground, fontSize: FONT_SIZE + 1, fontWeight: "600" }}>
                GPU Broker
              </Text>
            </View>
            <Text style={{ color: theme.colors.foregroundMuted, fontSize: SMALL_FONT_SIZE }}>
              {fleetSubtitle(data)}
            </Text>
          </View>
          {data.dashboardUrl ? (
            <Pressable
              accessibilityRole="link"
              accessibilityLabel="Open GPU Broker dashboard"
              onPress={() => {
                void openExternalUrl(data.dashboardUrl);
              }}
              style={({ hovered }: PressableStateCallbackType & { hovered?: boolean }) => ({
                flexDirection: "row",
                alignItems: "center",
                gap: 4,
                paddingHorizontal: 8,
                paddingVertical: 5,
                borderRadius: 6,
                borderWidth: 1,
                borderColor: theme.colors.border,
                backgroundColor: hovered ? theme.colors.surface2 : theme.colors.surface0,
              })}
            >
              <Text style={{ color: theme.colors.foreground, fontSize: SMALL_FONT_SIZE }}>
                Dashboard
              </Text>
              <Icon name="ExternalLink" size={11} color={theme.colors.foregroundMuted} />
            </Pressable>
          ) : null}
        </View>
      ) : null}

      <ScrollView
        style={{ flex: 1, minHeight: 0 }}
        contentContainerStyle={{
          gap: 8,
          paddingHorizontal: padding,
          paddingTop: data ? 0 : padding,
          paddingBottom: padding,
        }}
        alwaysBounceVertical={false}
      >
        {!data ? (
          <Text style={{ color: theme.colors.foregroundMuted, fontSize: FONT_SIZE }}>Loading...</Text>
        ) : (
          <>
            {data.error ? (
              <View
                style={{
                  padding: 8,
                  borderRadius: 6,
                  borderWidth: 1,
                  borderColor: theme.colors.statusDanger,
                  backgroundColor: theme.colors.surface0,
                }}
              >
                <Text style={{ color: theme.colors.statusDanger, fontSize: SMALL_FONT_SIZE }}>
                  {data.error}
                </Text>
              </View>
            ) : null}

            {data.devices.map((device) => (
              <DeviceCard
                key={device.id}
                theme={theme}
                device={device}
                localHost={data.server ?? data.hostname}
                onNavigate={close}
              />
            ))}

            {data.queue.length > 0 ? (
              <View
                style={{
                  gap: 6,
                  padding: 10,
                  borderRadius: 8,
                  borderWidth: 1,
                  borderColor: theme.colors.border,
                  backgroundColor: theme.colors.surface0,
                }}
              >
                <Text style={{ color: theme.colors.statusWarning, fontSize: SMALL_FONT_SIZE, fontWeight: "600" }}>
                  Queue ({data.queue.length})
                </Text>
                {data.queue.map((item, index) => (
                  <QueueRow
                    key={item.id}
                    theme={theme}
                    item={item}
                    totalDevices={data.totalDevices || data.devices.length}
                    first={index === 0}
                  />
                ))}
              </View>
            ) : null}
          </>
        )}
      </ScrollView>
    </View>
  );
}
