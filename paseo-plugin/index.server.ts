import type { PluginServerContext } from "@getpaseo/plugin/server";
import { withAttributedBroker } from "./server/agent-mcp";
import { startBrokerPoller } from "./server/poller";
import {
  DEFAULT_GPU_BROKER_SETTINGS,
  gpuBrokerSettings,
  gpuBrokerStateRpc,
  gpuBumpRpc,
} from "./shared/schema";

// How long an opening agent may wait for the first poll to find the broker.
const FIRST_POLL_WAIT_MS = 1500;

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
  server.handle(gpuBumpRpc, ({ id }) => poller.bump(id));

  // Give each agent a gpu-broker MCP server that names the agent, so its leases can link back to
  // it. Older daemons have no addHook; they just don't get attribution.
  const removeHook =
    typeof server.addHook === "function"
      ? server.addHook("agent.open.before", async ({ request }) => {
          if (
            !poller.settings().attributeAgents ||
            !request.capabilities.mcpServers ||
            request.purpose === "history"
          ) {
            return;
          }
          let brokerUrl = poller.reachableUrl();
          if (!brokerUrl) {
            // Right after the plugin starts, the first poll may still be running.
            await Promise.race([
              poller.read(),
              new Promise((resolve) => setTimeout(resolve, FIRST_POLL_WAIT_MS)),
            ]);
            brokerUrl = poller.reachableUrl();
          }
          // Without a broker that answers, keep the agent's own gpu-broker config rather than
          // replace it with one that fails.
          if (!brokerUrl) return;
          try {
            const mcpServers = withAttributedBroker(request, brokerUrl);
            if (!mcpServers) return;
            return { ...request, mcpServers };
          } catch {
            // Attribution is a nicety; never let it stop an agent from opening.
            return;
          }
        })
      : () => {};

  return () => {
    removeHook();
    unsubscribeSettings();
    poller.stop();
  };
}
