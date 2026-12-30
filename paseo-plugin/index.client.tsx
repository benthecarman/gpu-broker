import type { PluginClientContext } from "@getpaseo/plugin/client";
import { GPU_ICON } from "./client/icons";
import { GpuBrokerSettingsScreen } from "./client/settings";
import { GpuStatusItem } from "./client/sidebar";
import { GpuBrokerToolRow } from "./client/timeline";
import {
  GPU_BROKER_TIMELINE_KIND,
  GPU_BROKER_TIMELINE_VERSION,
  gpuBrokerToolCallSchema,
  transformGpuBrokerToolCall,
} from "./client/timeline-transform";

export default function contribute(client: PluginClientContext) {
  const removeFooter = client.addSidebarFooterItem({
    id: "gpu-status",
    title: "GPU status",
    Component: GpuStatusItem,
  });

  const removeSettings = client.addSettingsScreen({
    id: "settings",
    title: "GPU Broker",
    icon: GPU_ICON,
    Component: GpuBrokerSettingsScreen,
  });

  const removeTransformer = client.addTimelineTransformer?.({
    id: "gpu-broker-tools",
    query: { itemType: "tool_call" },
    transform: transformGpuBrokerToolCall,
  });

  const removeRenderer = client.addTimelineRenderer?.({
    kind: GPU_BROKER_TIMELINE_KIND,
    version: GPU_BROKER_TIMELINE_VERSION,
    schema: gpuBrokerToolCallSchema,
    Component: GpuBrokerToolRow,
  });

  return () => {
    removeRenderer?.();
    removeTransformer?.();
    removeFooter();
    removeSettings();
  };
}
