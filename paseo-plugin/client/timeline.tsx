import type { PluginTheme } from "@getpaseo/plugin";
import type { PluginTimelineItemProps } from "@getpaseo/plugin/client";
import { Icon } from "@getpaseo/plugin/client/ui";
import { useState } from "react";
import { Pressable, Text, View, type PressableStateCallbackType } from "react-native";
import { formatClockTime, formatDuration, statusColor, statusLabel } from "./format";
import { GPU_ICON } from "./icons";
import type { GpuBrokerToolCallData } from "./timeline-transform";

const ICON_SIZE = 13;
const CHEVRON_SIZE = 12;

function toneColor(theme: PluginTheme, tone: GpuBrokerToolCallData["tone"]): string {
  switch (tone) {
    case "accent":
      return theme.colors.accent;
    case "warning":
      return theme.colors.statusWarning;
    case "danger":
      return theme.colors.statusDanger;
    case "normal":
      return theme.colors.foregroundMuted;
  }
}

function deviceRowColor(theme: PluginTheme, status: string): string {
  if (
    status === "free" ||
    status === "leased" ||
    status === "shared" ||
    status === "unleased" ||
    status === "offline"
  ) {
    return statusColor(theme, status);
  }
  return theme.colors.foregroundMuted;
}

function deviceRowLabel(status: string): string {
  if (
    status === "free" ||
    status === "leased" ||
    status === "shared" ||
    status === "unleased" ||
    status === "offline"
  ) {
    return statusLabel(status);
  }
  return status;
}

function hasExpandableDetails(data: GpuBrokerToolCallData): boolean {
  if (data.error) return true;
  if (data.devices && data.devices.length > 0) return true;
  if (data.queue && data.queue.length > 0) return true;
  const lease = data.lease;
  if (!lease) return false;
  return Boolean(
    lease.holder ||
      lease.purpose ||
      lease.gpuUuid ||
      lease.host ||
      lease.expiresAt !== null ||
      lease.ttlMinutes !== null ||
      lease.endReason,
  );
}

/** Option A minimal inline timeline row matching Paseo's native tool call aesthetic. */
export function GpuBrokerToolRow({
  item,
  theme,
}: PluginTimelineItemProps<GpuBrokerToolCallData>) {
  const data = item.data;
  const [expanded, setExpanded] = useState(false);
  const expandable = hasExpandableDetails(data);
  const fontSize = theme.fontSize?.sm ?? 13;
  const detailFontSize = Math.max(11, fontSize - 1);

  const leaseMetaParts: string[] = [];
  if (data.lease?.host) leaseMetaParts.push(data.lease.host);
  if (data.lease?.gpuUuid) leaseMetaParts.push(`CUDA_VISIBLE_DEVICES=${data.lease.gpuUuid}`);
  if (data.lease?.ttlMinutes !== null && data.lease?.ttlMinutes !== undefined) {
    leaseMetaParts.push(`TTL ${formatDuration(data.lease.ttlMinutes * 60)}`);
  }
  if (
    data.lease?.expiresAt !== null &&
    data.lease?.expiresAt !== undefined &&
    (data.lease.state === "active" || data.lease.state === "waiting")
  ) {
    leaseMetaParts.push(`Renew before ${formatClockTime(data.lease.expiresAt)}`);
  }
  if (data.lease?.endReason) {
    leaseMetaParts.push(data.lease.endReason);
  }

  return (
    <View style={{ gap: 4 }}>
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={`${data.title}: ${data.summary}`}
        accessibilityState={expandable ? { expanded } : undefined}
        disabled={!expandable}
        onPress={() => {
          if (expandable) setExpanded((v) => !v);
        }}
        style={({ hovered }: PressableStateCallbackType & { hovered?: boolean }) => ({
          flexDirection: "row",
          alignItems: "center",
          gap: 7,
          paddingVertical: 4,
          paddingHorizontal: 6,
          marginHorizontal: -6,
          borderRadius: 6,
          backgroundColor: hovered && expandable ? theme.colors.surface2 : undefined,
        })}
      >
        {expandable ? (
          <Icon
            name={expanded ? "ChevronDown" : "ChevronRight"}
            size={CHEVRON_SIZE}
            color={theme.colors.foregroundMuted}
          />
        ) : (
          <View style={{ width: CHEVRON_SIZE }} />
        )}
        <Icon icon={GPU_ICON} size={ICON_SIZE} color={toneColor(theme, data.tone)} />
        <Text
          numberOfLines={1}
          style={{
            flexShrink: 0,
            color: theme.colors.foreground,
            fontSize,
            fontWeight: "500",
          }}
        >
          {data.title}
        </Text>
        {data.summary ? (
          <Text
            numberOfLines={1}
            style={{
              flex: 1,
              minWidth: 0,
              color:
                data.tone === "danger" ? theme.colors.statusDanger : theme.colors.foregroundMuted,
              fontSize: detailFontSize,
              fontVariant: ["tabular-nums"],
            }}
          >
            {data.summary}
          </Text>
        ) : null}
      </Pressable>

      {expanded && expandable ? (
        <View
          style={{
            marginLeft: 20,
            paddingHorizontal: 10,
            paddingVertical: 8,
            gap: 6,
            borderRadius: 6,
            borderWidth: 1,
            borderColor:
              data.tone === "danger" ? theme.colors.statusDanger : theme.colors.border,
            backgroundColor: theme.colors.surface1,
          }}
        >
          {data.error ? (
            <Text style={{ color: theme.colors.statusDanger, fontSize: detailFontSize }}>
              {data.error}
            </Text>
          ) : null}

          {data.devices && data.devices.length > 0 ? (
            <View style={{ gap: 4 }}>
              {data.devices.map((d) => (
                <View
                  key={d.id}
                  style={{
                    flexDirection: "row",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 8,
                  }}
                >
                  <View
                    style={{
                      flex: 1,
                      minWidth: 0,
                      flexDirection: "row",
                      alignItems: "center",
                      gap: 6,
                    }}
                  >
                    <Text
                      numberOfLines={1}
                      style={{
                        color: theme.colors.foreground,
                        fontSize: detailFontSize,
                        fontWeight: "500",
                      }}
                    >
                      {d.id}
                    </Text>
                    <Text
                      numberOfLines={1}
                      style={{
                        color: deviceRowColor(theme, d.status),
                        fontSize: detailFontSize,
                      }}
                    >
                      {deviceRowLabel(d.status)}
                    </Text>
                    {d.detail ? (
                      <Text
                        numberOfLines={1}
                        style={{
                          flex: 1,
                          minWidth: 0,
                          color: theme.colors.foregroundMuted,
                          fontSize: detailFontSize,
                        }}
                      >
                        {d.detail}
                      </Text>
                    ) : null}
                  </View>
                  {d.memText ? (
                    <Text
                      numberOfLines={1}
                      style={{
                        color: theme.colors.foregroundMuted,
                        fontSize: detailFontSize,
                        fontVariant: ["tabular-nums"],
                      }}
                    >
                      {d.memText}
                    </Text>
                  ) : null}
                </View>
              ))}
            </View>
          ) : null}

          {data.queue && data.queue.length > 0 ? (
            <View
              style={{
                gap: 3,
                paddingTop: data.devices && data.devices.length > 0 ? 4 : 0,
                borderTopWidth: data.devices && data.devices.length > 0 ? 1 : 0,
                borderTopColor: theme.colors.border,
              }}
            >
              <Text
                style={{
                  color: theme.colors.statusWarning,
                  fontSize: detailFontSize,
                  fontWeight: "500",
                }}
              >
                Queue ({data.queue.length})
              </Text>
              {data.queue.map((q, idx) => (
                <Text
                  key={`${q.holder}-${idx}`}
                  numberOfLines={1}
                  style={{ color: theme.colors.foregroundMuted, fontSize: detailFontSize }}
                >
                  {q.position !== null ? `#${q.position} ` : ""}
                  {q.holder} → {q.target}
                  {q.purpose ? ` · ${q.purpose}` : ""}
                </Text>
              ))}
            </View>
          ) : null}

          {data.lease ? (
            <View style={{ gap: 3 }}>
              {data.lease.holder || data.lease.purpose ? (
                <Text style={{ color: theme.colors.foregroundMuted, fontSize: detailFontSize }}>
                  {data.lease.holder ? (
                    <Text style={{ color: theme.colors.foreground, fontWeight: "500" }}>
                      {data.lease.holder}
                    </Text>
                  ) : null}
                  {data.lease.holder && data.lease.purpose ? " · " : ""}
                  {data.lease.purpose ?? ""}
                </Text>
              ) : null}
              {leaseMetaParts.length > 0 ? (
                <Text
                  style={{
                    color: theme.colors.foregroundMuted,
                    fontSize: detailFontSize,
                    fontVariant: ["tabular-nums"],
                  }}
                >
                  {leaseMetaParts.join(" · ")}
                </Text>
              ) : null}
            </View>
          ) : null}
        </View>
      ) : null}
    </View>
  );
}
