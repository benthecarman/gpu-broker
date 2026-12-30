import { describe, expect, it } from "vitest";
import {
  GPU_BROKER_TIMELINE_KIND,
  GPU_BROKER_TIMELINE_VERSION,
  gpuBrokerToolCallSchema,
  identifyGpuBrokerTool,
  transformGpuBrokerToolCall,
} from "../client/timeline-transform";

describe("timeline transformer", () => {
  type TransformItem = Parameters<typeof transformGpuBrokerToolCall>[0]["item"];

  function toolCall(overrides: Partial<TransformItem>): TransformItem {
    return {
      type: "tool_call",
      callId: "call-1",
      name: "mcp_gpu-broker_list_gpus",
      detail: { type: "unknown", input: {}, output: null },
      status: "completed",
      error: null,
      ...overrides,
    } as TransformItem;
  }

  it("recognizes gpu-broker tools across provider naming conventions and ignores others", () => {
    expect(identifyGpuBrokerTool(toolCall({ name: "mcp_gpu-broker_list_gpus" }))).toBe("list_gpus");
    expect(identifyGpuBrokerTool(toolCall({ name: "mcp__gpu-broker__request_gpu" }))).toBe(
      "request_gpu",
    );
    expect(identifyGpuBrokerTool(toolCall({ name: "gpu-broker.renew_gpu_lease" }))).toBe(
      "renew_gpu_lease",
    );
    expect(
      identifyGpuBrokerTool(
        toolCall({ name: "release", mcp: { server: "gpu-broker", tool: "release_gpu" } }),
      ),
    ).toBe("release_gpu");
    expect(identifyGpuBrokerTool(toolCall({ name: "run_command" }))).toBeNull();
    expect(identifyGpuBrokerTool(toolCall({ name: "mcp_other_list_gpus" }))).toBeNull();
    expect(
      transformGpuBrokerToolCall({ item: toolCall({ name: "run_command" }), phase: "complete" }),
    ).toBeUndefined();
  });

  it("transforms list_gpus calls into compact summaries with device rows", () => {
    const running = transformGpuBrokerToolCall({
      item: toolCall({ name: "mcp_gpu-broker_list_gpus", status: "running" }),
      phase: "streaming",
    });
    expect(running?.items).toHaveLength(1);
    const runningData = gpuBrokerToolCallSchema.parse(running?.items[0].data);
    expect(runningData.title).toBe("List GPUs");
    expect(runningData.summary).toBe("Checking GPUs...");

    const output = `summary\n\n${JSON.stringify({
      devices: [
        {
          id: "rtxpro6000",
          status: "leased",
          online: true,
          mem_used_mb: 14854,
          mem_total_mb: 97887,
          leases: [{ holder: "splice-ab", eta: null }],
        },
        {
          id: "rtx5090",
          status: "free",
          online: true,
          mem_used_mb: 29789,
          mem_total_mb: 32607,
          leases: [],
          idle_service: { unit: "local-model-5090.service", state: "running" },
        },
      ],
      queue: [],
    })}`;
    const done = transformGpuBrokerToolCall({
      item: toolCall({
        name: "mcp_gpu-broker_list_gpus",
        detail: { type: "unknown", input: {}, output },
      }),
      phase: "complete",
    });
    expect(done?.items[0]).toMatchObject({
      type: "plugin",
      kind: GPU_BROKER_TIMELINE_KIND,
      version: GPU_BROKER_TIMELINE_VERSION,
    });
    const parsed = gpuBrokerToolCallSchema.parse(done?.items[0].data);
    expect(parsed.summary).toBe("1 leased · 1 free");
    expect(parsed.devices).toHaveLength(2);
    expect(parsed.devices?.[0]).toMatchObject({
      id: "rtxpro6000",
      status: "leased",
      detail: "splice-ab",
    });
    expect(parsed.devices?.[1]).toMatchObject({
      id: "rtx5090",
      status: "free",
      detail: "idle: local-model-5090.service (running)",
    });
  });

  it("transforms request_gpu, renew_gpu_lease, and release_gpu across active, queued, and failed states", () => {
    const queuedOut = `Request L-7a321edf is WAITING\n\n${JSON.stringify({
      id: "L-7a321edf",
      holder: "ui-test",
      purpose: "shared test",
      state: "waiting",
      device: null,
      device_selector: "rtxpro6000",
      shared: true,
      mem_gb: 24,
      min_mem_gb: 0,
      queue_position: 2,
      ttl_minutes: 3,
      expires_at: null,
    })}`;
    const queued = transformGpuBrokerToolCall({
      item: toolCall({
        name: "mcp_gpu-broker_request_gpu",
        detail: {
          type: "unknown",
          input: { device: "rtxpro6000" },
          output: [{ type: "text", text: queuedOut }],
        },
      }),
      phase: "complete",
    });
    const queuedData = gpuBrokerToolCallSchema.parse(queued?.items[0].data);
    expect(queuedData.title).toBe("Request GPU");
    expect(queuedData.tone).toBe("warning");
    expect(queuedData.summary).toBe("Queued #2 for rtxpro6000 · 24 GB shared · L-7a321edf");

    const activeOut = `Lease L-c570728d is ACTIVE\n\n${JSON.stringify({
      id: "L-c570728d",
      holder: "splice-ab",
      purpose: "eval",
      state: "active",
      device: "rtxpro6000",
      host: "ben-ai-server",
      gpu_uuid: "GPU-abc",
      shared: false,
      mem_gb: null,
      ttl_minutes: 30,
      eta: null,
    })}`;
    const active = transformGpuBrokerToolCall({
      item: toolCall({
        name: "mcp__gpu-broker__renew_gpu_lease",
        detail: { type: "unknown", input: { lease_id: "L-c570728d" }, output: activeOut },
      }),
      phase: "complete",
    });
    const activeData = gpuBrokerToolCallSchema.parse(active?.items[0].data);
    expect(activeData.title).toBe("Renew GPU Lease");
    expect(activeData.tone).toBe("accent");
    expect(activeData.summary).toBe("Active on rtxpro6000 · TTL 30m · L-c570728d");

    const cancelledOut = `L-7a321edf is CANCELLED\n\n${JSON.stringify({
      id: "L-7a321edf",
      state: "cancelled",
      device: null,
      end_reason: "released by holder",
    })}`;
    const cancelled = transformGpuBrokerToolCall({
      item: toolCall({
        name: "mcp_gpu-broker_release_gpu",
        detail: { type: "unknown", input: { lease_id: "L-7a321edf" }, output: cancelledOut },
      }),
      phase: "complete",
    });
    const cancelledData = gpuBrokerToolCallSchema.parse(cancelled?.items[0].data);
    expect(cancelledData.title).toBe("Release GPU");
    expect(cancelledData.summary).toBe("Cancelled L-7a321edf");

    const failed = transformGpuBrokerToolCall({
      item: toolCall({
        name: "mcp_gpu-broker_request_gpu",
        status: "failed",
        error: "no device matches device='h100'",
      }),
      phase: "complete",
    });
    const failedData = gpuBrokerToolCallSchema.parse(failed?.items[0].data);
    expect(failedData.tone).toBe("danger");
    expect(failedData.summary).toBe("no device matches device='h100'");
  });
});
