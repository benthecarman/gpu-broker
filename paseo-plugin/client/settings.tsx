import {
  useSettings,
  type PluginSurfaceProps,
  type SettingsState,
} from "@getpaseo/plugin/client";
import {
  SettingsAction,
  SettingsCard,
  SettingsInput,
  SettingsSection,
  SettingsSelect,
  SettingsSwitch,
  useToast,
} from "@getpaseo/plugin/client/ui";
import { useCallback, useEffect, useState } from "react";
import { Text, View } from "react-native";
import {
  gpuBrokerSettings,
  type DeviceScope,
  type FooterMetric,
  type GpuBrokerSettings,
} from "../shared/schema";

type ReadySettings = Extract<SettingsState<typeof gpuBrokerSettings.schema>, { status: "ready" }>;

const METRIC_OPTIONS: readonly { label: string; value: FooterMetric }[] = [
  { label: "Compute % (with VRAM bar)", value: "util" },
  { label: "VRAM % (with compute bar)", value: "memory" },
];

const SCOPE_OPTIONS: readonly { label: string; value: DeviceScope }[] = [
  { label: "All GPUs in gpu-broker", value: "all" },
  { label: "Only GPUs on this host", value: "local" },
];

const POLL_OPTIONS = [
  { label: "2 seconds", value: "2" },
  { label: "3 seconds", value: "3" },
  { label: "5 seconds", value: "5" },
  { label: "10 seconds", value: "10" },
] as const;

export function GpuBrokerSettingsScreen({ theme }: PluginSurfaceProps) {
  const settings = useSettings(gpuBrokerSettings);
  const toast = useToast();
  const [brokerDraft, setBrokerDraft] = useState("");
  const [dashboardDraft, setDashboardDraft] = useState("");

  const ready: ReadySettings | null = settings.status === "ready" ? settings : null;

  useEffect(() => {
    if (!ready) return;
    setBrokerDraft(ready.values.brokerUrl);
    setDashboardDraft(ready.values.dashboardUrl);
  }, [ready?.revision]);

  const commit = useCallback(
    async (patch: Partial<GpuBrokerSettings>) => {
      if (!ready) return;
      const ok = await ready.save({ ...ready.values, ...patch }, ready.revision);
      if (!ok) {
        toast.error(settings.saveError ?? "Failed to save GPU Broker settings");
      }
    },
    [ready, settings.saveError, toast],
  );

  if (settings.status === "loading") {
    return (
      <View style={{ padding: 16 }}>
        <Text style={{ color: theme.colors.foregroundMuted }}>Loading settings...</Text>
      </View>
    );
  }

  if (settings.status === "error" || settings.status === "invalid") {
    return (
      <View style={{ padding: 16, gap: 12 }}>
        <Text style={{ color: theme.colors.statusDanger }}>{settings.error}</Text>
        <SettingsCard>
          <SettingsAction
            label="Reset settings"
            hint="Restore default GPU Broker plugin settings."
            actionLabel="Reset"
            disabled={settings.saving}
            onPress={() => {
              void settings.reset();
            }}
          />
        </SettingsCard>
      </View>
    );
  }

  const values = settings.values;
  const urlsDirty =
    brokerDraft.trim() !== values.brokerUrl.trim() ||
    dashboardDraft.trim() !== values.dashboardUrl.trim();

  return (
    <View style={{ gap: 16 }}>
      <SettingsSection title="Display">
        <SettingsCard>
          <SettingsSelect
            label="Sidebar footer metric"
            hint="Primary percentage shown next to each GPU. The bar underneath shows the other metric."
            value={values.footerMetric}
            options={METRIC_OPTIONS}
            disabled={settings.saving}
            onValueChange={(footerMetric) => {
              void commit({ footerMetric });
            }}
          />
          <SettingsSelect
            label="Devices"
            hint="Show every GPU tracked by gpu-broker (including remote Sparks) or only GPUs on this host."
            value={values.deviceScope}
            options={SCOPE_OPTIONS}
            disabled={settings.saving}
            onValueChange={(deviceScope) => {
              void commit({ deviceScope });
            }}
          />
          <SettingsSelect
            label="Refresh interval"
            hint="How often the plugin polls gpu-broker for updated GPU metrics."
            value={String(values.pollIntervalSec)}
            options={POLL_OPTIONS}
            disabled={settings.saving}
            onValueChange={(raw) => {
              const parsed = Number(raw);
              if (Number.isInteger(parsed) && parsed >= 2 && parsed <= 60) {
                void commit({ pollIntervalSec: parsed });
              }
            }}
          />
        </SettingsCard>
      </SettingsSection>

      <SettingsSection title="Agents">
        <SettingsCard>
          <SettingsSwitch
            label="Link leases to agents"
            hint="Give each new Claude Code or Codex session a gpu-broker MCP server that tells the broker which agent and workspace asked, so leases and their jobs link back here. It replaces the user-level MCP server named gpu-broker for that session. Takes effect when an agent next opens."
            value={values.attributeAgents}
            disabled={settings.saving}
            onValueChange={(attributeAgents) => {
              void commit({ attributeAgents });
            }}
          />
        </SettingsCard>
      </SettingsSection>

      <SettingsSection title="Connection">
        <SettingsCard>
          <SettingsInput
            label="Broker URL"
            hint="Leave blank to auto-detect ($GPU_BROKER_URL, ~/.config/gpu-broker/config.toml, localhost:7878, or Tailscale)."
            initialValue={values.brokerUrl}
            placeholder="Auto-detect"
            disabled={settings.saving}
            onChangeText={setBrokerDraft}
          />
          <SettingsInput
            label="Dashboard URL"
            hint="Opened when clicking Dashboard in the popover. Leave blank to derive automatically."
            initialValue={values.dashboardUrl}
            placeholder="Auto-detect"
            disabled={settings.saving}
            onChangeText={setDashboardDraft}
          />
          <SettingsAction
            label="Apply connection URLs"
            hint={settings.saveError ?? "Save changes to the Broker or Dashboard URL."}
            actionLabel="Save"
            disabled={settings.saving || !urlsDirty}
            onPress={() => {
              void commit({
                brokerUrl: brokerDraft.trim(),
                dashboardUrl: dashboardDraft.trim(),
              });
            }}
          />
        </SettingsCard>
      </SettingsSection>
    </View>
  );
}
