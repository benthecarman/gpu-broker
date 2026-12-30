import { findSvgIconProblem } from "@getpaseo/plugin";
import type { PluginServerContext, PluginSessionOpenRequest } from "@getpaseo/plugin/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  deviceMemPercent,
  deviceMemSplit,
  formatClockTime,
  formatCompactPercent,
  formatDuration,
  formatMemMb,
  formatPercent,
  formatQueueTarget,
  shortDeviceLabel,
  tempSeverity,
} from "../client/format";
import { deviceIcon, GPU_ICON, MOVE_TO_FRONT_ICON, SPARK_ICON } from "../client/icons";
import {
  buildAgentLink,
  buildWorkspaceLink,
  isAttributed,
  leaseLinksWorkspace,
  matchesLeaseHolder,
  matchesLeaseWorkspace,
  matchesProcessWorkspace,
} from "../client/workspace-link";
import contribute from "../index.server";
import { encodeHeaderValue, withAttributedBroker } from "../server/agent-mcp";
import {
  LOCAL_DEFAULT_URL,
  matchingQueueDevices,
  normalizeBrokerState,
  parseBrokerConfigToml,
  resolveBrokerUrls,
  startBrokerPoller,
} from "../server/poller";
import {
  DEFAULT_GPU_BROKER_SETTINGS,
  gpuBrokerStateRpc,
  gpuBumpRpc,
  type GpuBrokerSettings,
  type GpuLease,
  type GpuSample,
} from "../shared/schema";

describe("icons", () => {
  it("passes Paseo SVG icon validation and picks the right icon per device", () => {
    expect(findSvgIconProblem(GPU_ICON.svg)).toBeNull();
    expect(findSvgIconProblem(MOVE_TO_FRONT_ICON.svg)).toBeNull();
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

function lease(overrides: Partial<GpuLease> = {}): GpuLease {
  return {
    id: "L-92aa11b8",
    holder: "qwen4-expert-study-p2",
    purpose: "vLLM expert study",
    state: "active",
    device: "rtxpro6000",
    deviceSelector: "rtxpro6000",
    shared: false,
    memGb: null,
    minMemGb: 0,
    eta: null,
    expiresAt: null,
    expiresInS: null,
    overdue: false,
    createdAt: null,
    grantedAt: null,
    matchingDevices: [],
    paseoAgentId: null,
    paseoWorkspaceId: null,
    cwd: null,
    ...overrides,
  };
}

describe("lease links", () => {
  const ws = {
    id: "wks_de170c28b00c0018",
    directory: "/home/alice/.paseo/worktrees/26youn20/married-squirrel",
    name: "married-squirrel",
    title: "Qwen4 expert study",
  };

  it("links an attributed lease to its workspace by id, or else by cwd", () => {
    expect(matchesLeaseWorkspace(lease({ paseoWorkspaceId: ws.id }), ws)).toBe(true);
    expect(matchesLeaseWorkspace(lease({ paseoWorkspaceId: "wks_other", cwd: ws.directory }), ws)).toBe(
      false,
    );
    expect(matchesLeaseWorkspace(lease({ cwd: `${ws.directory}/experiments` }), ws)).toBe(true);
    expect(matchesLeaseWorkspace(lease({ cwd: `${ws.directory}-2` }), ws)).toBe(false);
    expect(matchesLeaseWorkspace(lease(), ws)).toBe(false);
    expect(buildAgentLink("srv 1", "agent/42")).toBe("paseo://h/srv%201/agent/agent%2F42");
  });

  it("falls back to the holder name only for leases with no attribution", () => {
    expect(isAttributed(lease())).toBe(false);
    expect(matchesLeaseHolder(lease({ holder: "Married-Squirrel " }), ws)).toBe(true);
    expect(matchesLeaseHolder(lease({ holder: "qwen4 expert study" }), ws)).toBe(true);
    expect(matchesLeaseHolder(lease({ holder: "qwen4-expert-study-p2" }), ws)).toBe(false);
    expect(matchesLeaseHolder(lease({ holder: "married-squirrel", paseoAgentId: "a-1" }), ws)).toBe(
      false,
    );
  });

  it("knows when a process's workspace is already shown on a lease", () => {
    const hungryQuail = {
      id: "wks_e3af25a14594b963",
      directory: "/home/ben/.paseo/worktrees/26youn20/hungry-quail",
      name: "hungry-quail",
      title: "Aggregate refusal-reduction findings and plan",
    };
    const attributed = lease({ holder: "spellbreaker-wave1-ratchet", paseoWorkspaceId: hungryQuail.id });
    expect(leaseLinksWorkspace([attributed], hungryQuail)).toBe(true);
    expect(leaseLinksWorkspace([lease({ cwd: `${hungryQuail.directory}/runs` })], hungryQuail)).toBe(true);
    expect(leaseLinksWorkspace([lease({ holder: "hungry-quail" })], hungryQuail)).toBe(true);
    expect(leaseLinksWorkspace([lease({ paseoWorkspaceId: "wks_other" })], hungryQuail)).toBe(false);
    expect(leaseLinksWorkspace([], hungryQuail)).toBe(false);
  });
});

describe("agent MCP attribution", () => {
  const request = {
    agentId: "099c97e0-bbbd-48e2-9dbc-0f841eac19b3",
    workspaceId: "wks_de170c28b00c0018",
    cwd: "/home/alice/projets/été",
    provider: "claude",
    mcpServers: {},
  };

  it("adds an attributed gpu-broker server, encoding paths that aren't ASCII", () => {
    const servers = withAttributedBroker(request, "http://127.0.0.1:7878/");
    expect(servers?.["gpu-broker"]).toEqual({
      type: "http",
      url: "http://127.0.0.1:7878/mcp",
      headers: {
        "X-Paseo-Agent-Id": request.agentId,
        "X-Paseo-Workspace-Id": request.workspaceId,
        "X-Paseo-Cwd": encodeHeaderValue(request.cwd),
      },
    });
    const encoded = encodeHeaderValue(request.cwd);
    expect(encoded).toMatch(/^=\?base64\?.+\?=$/);
    expect(Buffer.from(encoded.slice(9, -2), "base64").toString("utf8")).toBe(request.cwd);
    expect(encodeHeaderValue("/plain/path")).toBe("/plain/path");
  });

  it("adds a server only for providers that replace their own by name", () => {
    expect(withAttributedBroker({ ...request, provider: "codex" }, "http://h")).not.toBeNull();
    for (const provider of ["antigravity", "grok", "maple", "opencode"]) {
      expect(withAttributedBroker({ ...request, provider }, "http://h")).toBeNull();
    }
    // Headers on a server Paseo already passes are fine for any provider.
    const existing = { "gpu-broker": { type: "http" as const, url: "https://gpu.example/mcp" } };
    expect(
      withAttributedBroker({ ...request, provider: "antigravity", mcpServers: existing }, "http://h"),
    ).not.toBeNull();
  });

  it("keeps a gpu-broker server Paseo already gives the session", () => {
    const http = withAttributedBroker(
      {
        ...request,
        workspaceId: null,
        mcpServers: {
          "gpu-broker": { type: "http", url: "https://gpu.example/mcp", headers: { A: "1" } },
        },
      },
      "http://127.0.0.1:7878",
    );
    expect(http?.["gpu-broker"]).toEqual({
      type: "http",
      url: "https://gpu.example/mcp",
      headers: { A: "1", "X-Paseo-Agent-Id": request.agentId, "X-Paseo-Cwd": expect.any(String) },
    });
    expect(
      withAttributedBroker(
        { ...request, mcpServers: { "gpu-broker": { type: "stdio", command: "gpu-broker", args: ["mcp"] } } },
        "http://127.0.0.1:7878",
      ),
    ).toBeNull();
  });
});

describe("agent.open.before hook", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  type OpenHook = (
    input: { request: PluginSessionOpenRequest },
    context: unknown,
  ) => Promise<{ mcpServers?: PluginSessionOpenRequest["mcpServers"] } | void>;

  function load(settings: Partial<GpuBrokerSettings> = {}, reachable = true) {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        reachable
          ? new Response(JSON.stringify({ now: 1, devices: [], queue: [] }), { status: 200 })
          : new Response("down", { status: 503 }),
      ),
    );
    const hooks: Record<string, OpenHook> = {};
    const values = { ...DEFAULT_GPU_BROKER_SETTINGS, ...settings };
    const ctx = {
      registerSettings: () => ({
        read: async () => ({ status: "ready", values }),
        subscribe: () => () => {},
      }),
      handle: () => {},
      addHook: (name: string, handler: OpenHook) => {
        hooks[name] = handler;
        return () => {};
      },
    } as unknown as PluginServerContext;
    const cleanup = contribute(ctx);
    return { hook: hooks["agent.open.before"], cleanup: cleanup as () => void };
  }

  function openRequest(overrides: Partial<PluginSessionOpenRequest> = {}): PluginSessionOpenRequest {
    return {
      agentId: "agent-1",
      workspaceId: "wks_1",
      provider: "claude",
      cwd: "/work/tree",
      reason: "create",
      purpose: "interactive",
      title: null,
      background: false,
      labels: {},
      metadata: {},
      capabilities: { tools: true, disabledTools: [], appendSystemPrompt: true, mcpServers: true },
      tools: [],
      env: {},
      mcpServers: { paseo: { type: "http", url: "http://127.0.0.1:6767/mcp" } },
      ...overrides,
    };
  }

  it("gives an opening agent an attributed gpu-broker server", async () => {
    const { hook, cleanup } = load();
    try {
      const result = await hook({ request: openRequest() }, {});
      expect(result?.mcpServers?.paseo).toBeDefined();
      const broker = result?.mcpServers?.["gpu-broker"];
      expect(broker?.type).toBe("http");
      expect(broker && "url" in broker ? broker.url : "").toMatch(/\/mcp$/);
      expect(broker && "headers" in broker ? broker.headers : {}).toMatchObject({
        "X-Paseo-Agent-Id": "agent-1",
        "X-Paseo-Workspace-Id": "wks_1",
        "X-Paseo-Cwd": "/work/tree",
      });
    } finally {
      cleanup();
    }
  });

  it("leaves sessions alone when it can't or shouldn't attribute", async () => {
    const on = load();
    try {
      const noMcp = openRequest({
        capabilities: { tools: true, disabledTools: [], appendSystemPrompt: true, mcpServers: false },
      });
      expect(await on.hook({ request: noMcp }, {})).toBeUndefined();
      expect(await on.hook({ request: openRequest({ purpose: "history" }) }, {})).toBeUndefined();
      expect(await on.hook({ request: openRequest({ provider: "antigravity" }) }, {})).toBeUndefined();
    } finally {
      on.cleanup();
    }
    const off = load({ attributeAgents: false });
    try {
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(await off.hook({ request: openRequest() }, {})).toBeUndefined();
    } finally {
      off.cleanup();
    }
    const down = load({}, false);
    try {
      expect(await down.hook({ request: openRequest() }, {})).toBeUndefined();
    } finally {
      down.cleanup();
    }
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
    const proc = { pid: 1, name: "", label: "", user: null, elapsedS: null, cwd: null, beforeLease: false };
    const split = deviceMemSplit({
      memUsedMb: 90000,
      memTotalMb: 100000,
      processes: [
        { ...proc, memMb: 80000, idleService: true },
        { ...proc, memMb: 5000, idleService: false },
      ],
    });
    expect(split.activePct).toBeCloseTo(10, 5);
    expect(split.idlePct).toBeCloseTo(80, 5);
    expect(split.idleMb).toBe(80000);
    // A stale process reading can't make the idle share exceed what is in use.
    expect(
      deviceMemSplit({
        memUsedMb: 1000,
        memTotalMb: 100000,
        processes: [{ ...proc, memMb: 80000, idleService: true }],
      }),
    ).toEqual({ activePct: 0, idlePct: 1, idleMb: 1000 });
    expect(formatClockTime(new Date(2026, 0, 1, 15, 5, 0).getTime() / 1000)).toBe("3:05 PM");
    expect(formatClockTime(new Date(2026, 0, 1, 0, 12, 0).getTime() / 1000)).toBe("12:12 AM");
    expect([43, 79, 80, 85, 89.9, 90, 95].map((t) => tempSeverity(t))).toEqual([
      "normal",
      "normal",
      "warning",
      "warning",
      "warning",
      "critical",
      "critical",
    ]);
    const pro6000 = { tempWarnC: 83, tempCriticalC: 92 };
    expect([82, 83, 91, 92].map((t) => tempSeverity(t, pro6000))).toEqual([
      "normal",
      "warning",
      "warning",
      "critical",
    ]);
  });

  it("formats queue targets by matching GPU instead of raw host or tag selectors", () => {
    const fleet = [
      { id: "rtxpro6000", host: "ben-ai-server", memoryGb: 96, tags: ["ben-ai-server", "local"] },
      { id: "rtx5090", host: "ben-ai-server", memoryGb: 32, tags: ["ben-ai-server", "local"] },
      { id: "spark-alpha", host: "spark-alpha", memoryGb: 120, tags: ["spark", "spark-alpha"] },
      { id: "spark-bravo", host: "spark-bravo", memoryGb: 120, tags: ["spark", "spark-bravo"] },
    ];
    const targetFor = (overrides: Partial<GpuLease>) => {
      const q = lease(overrides);
      return formatQueueTarget(
        { ...q, matchingDevices: matchingQueueDevices(q, fleet) },
        fleet.length,
      );
    };

    expect(targetFor({ deviceSelector: "ben-ai-server", minMemGb: 0 })).toBe(
      "rtxpro6000 / rtx5090",
    );
    expect(targetFor({ deviceSelector: "ben-ai-server", minMemGb: 48 })).toBe("rtxpro6000");
    expect(
      targetFor({ deviceSelector: "ben-ai-server", shared: true, memGb: 31 }),
    ).toBe("rtxpro6000 · 31 GB");
    expect(targetFor({ deviceSelector: "rtx5090" })).toBe("rtx5090");
    expect(targetFor({ deviceSelector: "spark" })).toBe("spark-alpha / spark-bravo");
    expect(targetFor({ deviceSelector: "any", minMemGb: 0 })).toBe("any GPU");
    expect(targetFor({ deviceSelector: "any", minMemGb: 80 })).toBe(
      "rtxpro6000 / spark-alpha / spark-bravo",
    );
    expect(targetFor({ deviceSelector: "any", shared: true, memGb: 16 })).toBe("any GPU · 16 GB");
    // Single-GPU fleet names that GPU directly even for "any".
    expect(
      formatQueueTarget(
        {
          deviceSelector: "any",
          matchingDevices: matchingQueueDevices(lease({ deviceSelector: "any" }), [fleet[0]]),
          shared: false,
          memGb: null,
        },
        1,
      ),
    ).toBe("rtxpro6000");
    // Falls back to the raw selector when no known devices match.
    expect(targetFor({ deviceSelector: "h100" })).toBe("h100");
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
        temp_warn_c: 83,
        temp_critical_c: 92,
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
            paseo_agent_id: "agent-1",
            paseo_workspace_id: "wks_1",
            cwd: "",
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
    expect([first.devices[0].tempWarnC, first.devices[0].tempCriticalC]).toEqual([83, 92]);
    expect([first.devices[1].tempWarnC, first.devices[1].tempCriticalC]).toEqual([80, 90]);
    const [held] = first.devices[0].leases;
    expect([held.paseoAgentId, held.paseoWorkspaceId, held.cwd]).toEqual(["agent-1", "wks_1", null]);
    // A broker that predates attribution sends none.
    const old = normalizeBrokerState(
      {
        ...samplePayload,
        devices: [{ ...samplePayload.devices[0], leases: [{ id: "L-1", holder: "h" }] }],
      },
      new Map(),
    );
    expect(old.devices[0].leases[0].paseoAgentId).toBeNull();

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

  function bumpBroker(respond: () => Response) {
    const waiter = (id: string) => ({ id, holder: id, purpose: "x", state: "waiting" });
    let order = ["L-1", "L-2"];
    const posts: string[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push(url);
        const response = respond();
        if (response.ok) order = ["L-2", "L-1"];
        return response;
      }
      return new Response(JSON.stringify({ ...samplePayload, queue: order.map(waiter) }));
    }) as unknown as typeof fetch;
    return { posts, poller: startBrokerPoller(DEFAULT_GPU_BROKER_SETTINGS, fetchMock) };
  }

  it("moves a request to the front and returns the new queue", async () => {
    const { posts, poller } = bumpBroker(() => new Response("{}"));
    try {
      expect((await poller.read()).queue.map((q) => q.id)).toEqual(["L-1", "L-2"]);
      const result = gpuBumpRpc.output.parse(await poller.bump("L-2"));
      expect(posts).toEqual([`${poller.reachableUrl()}/api/leases/L-2/bump`]);
      expect(result.error).toBeNull();
      expect(result.state.queue.map((q) => q.id)).toEqual(["L-2", "L-1"]);
    } finally {
      poller.stop();
    }
    expect(gpuBumpRpc.input.safeParse({ id: "L-1/../x" }).success).toBe(false);
  });

  it("reports why a request could not be moved", async () => {
    const cases: [number, string, RegExp][] = [
      [409, "request L-2 is cancelled", /^request L-2 is cancelled$/],
      [404, "no route for POST /api/leases/L-2/bump", /too old/],
    ];
    for (const [status, error, expected] of cases) {
      const { poller } = bumpBroker(() => new Response(JSON.stringify({ error }), { status }));
      try {
        await poller.read();
        const result = await poller.bump("L-2");
        expect(result.error).toMatch(expected);
        expect(result.state.queue).toHaveLength(2);
      } finally {
        poller.stop();
      }
    }
  });

  it("uses daemon public_url for dashboard link and supports local device filtering", async () => {
    const fetchMock = vi.fn(async () => {
      return new Response(
        JSON.stringify({
          ...samplePayload,
          queue: [
            {
              id: "L-1111aaaa",
              holder: "spark-job",
              purpose: "eval",
              state: "waiting",
              device_selector: "spark",
              min_mem_gb: 0,
              shared: false,
            },
          ],
        }),
        {
          status: 200,
          headers: { "Content-Type": "application/json" },
        },
      );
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
      expect(parsed.totalDevices).toBe(2);
      // Queue targets resolve against the full fleet even when local-only scope hides remote GPUs.
      expect(parsed.queue[0].matchingDevices).toEqual(["spark-alpha"]);
    } finally {
      poller.stop();
    }
  });
});
