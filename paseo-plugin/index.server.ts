import type { PluginServerContext } from "@getpaseo/plugin/server";
import { startBrokerPoller } from "./server/poller";
import {
  DEFAULT_GPU_BROKER_SETTINGS,
  gpuBrokerSettings,
  gpuBrokerStateRpc,
} from "./shared/schema";

export default function contribute(server: PluginServerContext) {
  const settingsStore = server.registerSettings(gpuBrokerSettings);
  const poller = startBrokerPoller(DEFAULT_GPU_BROKER_SETTINGS);

  void settingsStore
    .read()
    .then((state) => {
      if (state.status === "ready") {
        poller.updateSettings(state.values);
      }
    })
    .catch(() => {});

  const unsubscribeSettings = settingsStore.subscribe((state) => {
    if (state.status === "ready") {
      poller.updateSettings(state.values);
    }
  });

  server.handle(gpuBrokerStateRpc, () => poller.read());

  return () => {
    unsubscribeSettings();
    poller.stop();
  };
}
