import { findSvgIconProblem } from "@getpaseo/plugin";
import { describe, expect, it, vi } from "vitest";
import {
  deviceMemPercent,
  formatClockTime,
  formatCompactPercent,
  formatDuration,
  formatMemMb,
  formatPercent,
  shortDeviceLabel,
} from "../client/format";
import { deviceIcon, GPU_ICON, SPARK_ICON } from "../client/icons";
import { buildWorkspaceLink, matchesProcessWorkspace } from "../client/workspace-link";
import {
  LOCAL_DEFAULT_URL,
  normalizeBrokerState,
  parseBrokerConfigToml,
  resolveBrokerUrls,
  startBrokerPoller,
} from "../server/poller";
import { DEFAULT_GPU_BROKER_SETTINGS, gpuBrokerStateRpc, type GpuSample } from "../shared/schema";

describe("icons", () => {
  it("passes Paseo SVG icon validation and picks the right icon per device", () => {
    expect(findSvgIconProblem(GPU_ICON.svg)).toBeNull();
    expect(findSvgIconProblem(SPARK_ICON.svg)).toBeNull();
    expect(
      deviceIcon({ id: "rtx5090", name: "RTX 5090", tags: ["local"], unifiedMemory: false }),
    ).toBe(GPU_ICON);
    expect(
      deviceIcon({
        id: "spark-alpha",
        name: "DGX Spark (alpha)",
        tags: ["spark"],
        unifiedMemory: true,
      }),
    ).toBe(SPARK_ICON);
  });
});

describe("workspace links", () => {
  it("matches processes by cwd or paseo label and builds valid paseo:// links", () => {
    const ws = {
      directory: "/home/alice/.paseo/worktrees/26youn20/married-squirrel",
      name: "married-squirrel",
      projectId: "26youn20",
    };
    expect(
      matchesProcessWorkspace({ cwd: ws.directory, label: "python3" }, ws),
    ).toBe(true);
    expect(
      matchesProcessWorkspace({ cwd: `${ws.directory}/sub/dir`, label: "python3" }, ws),
    ).toBe(true);
    expect(
      matchesProcessWorkspace({ cwd: null, label: "paseo:26youn20/married-squirrel" }, ws),
    ).toBe(true);
    expect(
      matchesProcessWorkspace({ cwd: "/home/alice/other", label: "docker:local-model" }, ws),
    ).toBe(false);
    expect(buildWorkspaceLink("srv-1", "ws-42")).toBe("paseo://h/srv-1/workspace/ws-42");
  });
});

describe("formatting", () => {
  it("derives compact labels for fleet GPUs and generic models", () => {
    expect(shortDeviceLabel({ id: "rtxpro6000", name: "RTX PRO 6000 Max-Q" })).toBe("6000");
    expect(shortDeviceLabel({ id: "rtx5090", name: "RTX 5090" })).toBe("5090");
    expect(shortDeviceLabel({ id: "spark-alpha", name: "DGX Spark (alpha)" })).toBe("α");
    expect(shortDeviceLabel({ id: "spark-bravo", name: "DGX Spark (bravo)" })).toBe("β");
    expect(shortDeviceLabel({ id: "h100-0", name: "NVIDIA H100 80GB HBM3" })).toBe("H100");
    expect(shortDeviceLabel({ id: "gpu-custom", name: "Custom Accelerator" })).toBe("custo");
  });

  it("formats percentages, memory, durations, and AM/PM clock times", () => {
    expect(formatPercent(0)).toBe("0%");
    expect(formatPercent(0.4)).toBe("0.4%");
    expect(formatPercent(9.94)).toBe("9.9%");
    expect(formatPercent(9.96)).toBe("10%");
    expect(formatPercent(80)).toBe("80%");
    expect(formatCompactPercent(67.4)).toBe("67%");
    expect(formatMemMb(696)).toBe("696 MiB");
    expect(formatMemMb(76670)).toBe("74.9 GiB");
    expect(formatDuration(45)).toBe("45s");
    expect(formatDuration(1898)).toBe("31m");
    expect(formatDuration(4 * 3600 + 28 * 60)).toBe("4h 28m");
    expect(deviceMemPercent({ memUsedMb: 76670, memTotalMb: 97887 })).toBeCloseTo(78.32, 1);
    expect(formatClockTime(new Date(2026, 0, 1, 15, 5, 0).getTime() / 1000)).toBe("3:05 PM");
    expect(formatClockTime(new Date(2026, 0, 1, 0, 12, 0).getTime() / 1000)).toBe("12:12 AM");
  });
});

describe("config and URL resolution", () => {
  it("parses gpu-broker TOML config", () => {
    const parsed = parseBrokerConfigToml(`
      [server]
      bind = "127.0.0.1" # local only
      port = 7879
      allowed_hosts = ["gpu-broker.example.ts.net"]

      [client]
      url = "http://127.0.0.1:7879/"
    `);
    expect(parsed).toEqual({
      clientUrl: "http://127.0.0.1:7879/",
      serverBind: "127.0.0.1",
      serverPort: 7879,
      allowedHosts: ["gpu-broker.example.ts.net"],
    });
  });

  it("prefers explicit settings, then env, then config, then localhost default", () => {
    expect(
      resolveBrokerUrls({ brokerUrl: "http://10.0.0.5:7878/", dashboardUrl: "" }, {}, null),
    ).toEqual({
      candidates: ["http://10.0.0.5:7878"],
      dashboardUrl: "http://10.0.0.5:7878",
    });

    expect(
      resolveBrokerUrls(
        { brokerUrl: "", dashboardUrl: "" },
        { GPU_BROKER_URL: "https://example.ts.net/" },
        null,
      ),
    ).toEqual({
      candidates: ["https://example.ts.net"],
      dashboardUrl: "https://example.ts.net",
    });

    expect(
      resolveBrokerUrls(
        { brokerUrl: "", dashboardUrl: "" },
        {},
        {
          clientUrl: null,
          serverBind: "127.0.0.1",
          serverPort: 7878,
          allowedHosts: ["gpu-broker.example.ts.net"],
        },
      ),
    ).toEqual({
      candidates: [LOCAL_DEFAULT_URL],
      dashboardUrl: "https://gpu-broker.example.ts.net",
    });
  });
});

describe("state normalization and poller", () => {
  const samplePayload = {
    now: 1797023044,
    server: "gpu-server",
    public_url: "https://gpu-broker.example.ts.net",
    devices: [
      {
        id: "rtxpro6000",
        name: "RTX PRO 6000 Max-Q",
        host: "gpu-server",
        memory_gb: 96,
        tags: ["gpu-server", "local"],
        online: true,
        error: null,
        last_seen: 1797023040,
        util_pct: 80,
        mem_used_mb: 76670,
        mem_total_mb: 97887,
        unified_memory: false,
        temp_c: 82,
        power_w: 200.15,
        status: "leased",
        unleased: false,
        waiting: 0,
        shared_leases: 0,
        reserved_gb: 0,
        shared_room_gb: null,
        over_reserved_gb: null,
        leases: [
          {
            id: "L-92aa11b8",
            holder: "qwen-study",
            purpose: "Training run",
            state: "active",
            device: "rtxpro6000",
            device_selector: "rtxpro6000",
            shared: false,
            mem_gb: null,
            min_mem_gb: 0,
            eta: 1797049914,
            expires_at: 1797049914,
            expires_in_s: 26870,
            overdue: false,
            created_at: 1797009754,
            granted_at: 1797009754,
          },
        ],
        processes: [
          {
            pid: 1234,
            name: "python",
            label: "paseo:26youn20/married-squirrel",
            user: "alice",
            mem_mb: 76624,
            elapsed_s: 1898,
            idle_service: false,
            before_lease: false,
          },
        ],
        idle_service: {
          unit: "local-model.service",
          state: "stopped",
          start_in_s: null,
          error: null,
        },
      },
      {
        id: "spark-alpha",
        name: "DGX Spark (alpha)",
        host: "spark-alpha",
        memory_gb: 120,
        tags: ["spark-alpha", "spark"],
        online: true,
        error: null,
        last_seen: 1797023040,
        util_pct: 0,
        mem_used_mb: 4450,
        mem_total_mb: 124544,
        unified_memory: true,
        temp_c: 42,
        power_w: 7.95,
        status: "free",
        unleased: false,
        waiting: 0,
        shared_leases: 0,
        reserved_gb: 0,
        shared_room_gb: 114,
        over_reserved_gb: null,
        leases: [],
        processes: [],
        idle_service: null,
      },
    ],
    queue: [],
  };

  it("accumulates rolling history per device", () => {
    const history = new Map<string, GpuSample[]>();
    const first = normalizeBrokerState(samplePayload, history);
    expect(first.devices).toHaveLength(2);
    expect(first.devices[0].history).toHaveLength(1);
    expect(first.devices[0].history[0].utilPct).toBe(80);

    const second = normalizeBrokerState(
      {
        ...samplePayload,
        now: 1797023047,
        devices: [{ ...samplePayload.devices[0], util_pct: 65 }, samplePayload.devices[1]],
      },
      history,
    );
    expect(second.devices[0].history.map((s) => s.utilPct)).toEqual([80, 65]);
  });

  it("uses daemon public_url for dashboard link and supports local device filtering", async () => {
    const fetchMock = vi.fn(async () => {
      return new Response(JSON.stringify(samplePayload), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as unknown as typeof fetch;

    const poller = startBrokerPoller(
      { ...DEFAULT_GPU_BROKER_SETTINGS, deviceScope: "local" },
      fetchMock,
    );
    try {
      const state = await poller.read();
      const parsed = gpuBrokerStateRpc.output.parse(state);
      expect(parsed.error).toBeNull();
      expect(parsed.brokerUrl).toBe(LOCAL_DEFAULT_URL);
      expect(parsed.dashboardUrl).toBe("https://gpu-broker.example.ts.net");
      expect(parsed.devices.map((d) => d.id)).toEqual(["rtxpro6000"]);
    } finally {
      poller.stop();
    }
  });
});
