import type { PluginSvgIcon } from "@getpaseo/plugin";
import type { GpuDevice } from "../shared/schema";

/**
 * Lucide-style 24x24 GPU card icon (2px stroke) so it matches host-monitor's Cpu/MemoryStick icons
 * across every Paseo version without relying on a specific Lucide release.
 */
export const GPU_ICON: PluginSvgIcon = {
  svg: [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">',
    '<path d="M2 21V3"/>',
    '<path d="M2 5h18a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H2.26"/>',
    '<path d="M7 17v3a1 1 0 0 0 1 1h5a1 1 0 0 0 1-1v-3"/>',
    '<circle cx="16" cy="11" r="2"/>',
    '<circle cx="8" cy="11" r="2"/>',
    "</svg>",
  ].join(""),
};

/**
 * Lucide-style 24x24 mini-chassis icon (2px stroke) with vertical front grill lines and desktop
 * feet, echoing the physical DGX Spark hardware.
 */
export const SPARK_ICON: PluginSvgIcon = {
  svg: [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">',
    '<rect x="2.5" y="5" width="19" height="13" rx="2.5"/>',
    '<path d="M7 8.5v6"/>',
    '<path d="M12 8.5v6"/>',
    '<path d="M17 8.5v6"/>',
    '<path d="M6.5 18v2"/>',
    '<path d="M17.5 18v2"/>',
    "</svg>",
  ].join(""),
};

/** Lucide's arrow-up-to-line: move a request to the front of the queue. */
export const MOVE_TO_FRONT_ICON: PluginSvgIcon = {
  svg: [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">',
    '<path d="M5 3h14"/>',
    '<path d="m18 13-6-6-6 6"/>',
    '<path d="M12 7v14"/>',
    "</svg>",
  ].join(""),
};

export function isSparkDevice(
  device: Pick<GpuDevice, "id" | "name" | "tags" | "unifiedMemory">,
): boolean {
  if (device.unifiedMemory) return true;
  if (device.tags.some((t) => t.toLowerCase() === "spark")) return true;
  return /\bspark\b/i.test(device.name) || /^spark[-_]/i.test(device.id);
}

export function deviceIcon(
  device: Pick<GpuDevice, "id" | "name" | "tags" | "unifiedMemory">,
): PluginSvgIcon {
  return isSparkDevice(device) ? SPARK_ICON : GPU_ICON;
}
