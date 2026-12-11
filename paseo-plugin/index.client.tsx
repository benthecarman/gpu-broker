import type { PluginClientContext } from "@getpaseo/plugin/client";
import { GPU_ICON } from "./client/icons";
import { GpuBrokerSettingsScreen } from "./client/settings";
import { GpuStatusItem } from "./client/sidebar";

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

  return () => {
    removeFooter();
    removeSettings();
  };
}
