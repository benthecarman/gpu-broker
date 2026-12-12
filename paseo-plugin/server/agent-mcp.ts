import type { PluginSessionOpenRequest } from "@getpaseo/plugin/server";

/**
 * The name agents already know gpu-broker by (the README's `claude mcp add` / Codex config use it).
 * Reusing it makes the per-agent server replace the user-level one instead of adding a second copy
 * of every tool: Codex takes it as a `mcp_servers.gpu-broker` override, and Claude Code prefers a
 * session's own MCP config over the user's.
 */
export const BROKER_MCP_SERVER_NAME = "gpu-broker";

/**
 * Providers known to let a session's MCP server replace the user's server of the same name.
 * Others may keep both (Antigravity adds the second as `gpu-broker_<hash>`), listing every tool
 * twice, so they keep their own config and go unattributed.
 */
export const REPLACING_PROVIDERS: ReadonlySet<string> = new Set(["claude", "codex"]);

export const ATTRIBUTION_HEADERS = {
  agentId: "X-Paseo-Agent-Id",
  workspaceId: "X-Paseo-Workspace-Id",
  cwd: "X-Paseo-Cwd",
} as const;

type SessionMcpServers = PluginSessionOpenRequest["mcpServers"];

/** Header values must be printable ASCII; anything else goes base64, the way MCP sends tool names. */
export function encodeHeaderValue(value: string): string {
  return /^[\x20-\x7e]*$/.test(value)
    ? value
    : `=?base64?${Buffer.from(value, "utf8").toString("base64")}?=`;
}

export function attributionHeaders(
  request: Pick<PluginSessionOpenRequest, "agentId" | "workspaceId" | "cwd">,
): Record<string, string> {
  const headers: Record<string, string> = {
    [ATTRIBUTION_HEADERS.agentId]: encodeHeaderValue(request.agentId),
  };
  if (request.workspaceId) {
    headers[ATTRIBUTION_HEADERS.workspaceId] = encodeHeaderValue(request.workspaceId);
  }
  if (request.cwd) {
    headers[ATTRIBUTION_HEADERS.cwd] = encodeHeaderValue(request.cwd);
  }
  return headers;
}

/**
 * The session's MCP servers with an attributed gpu-broker server, or null to leave them alone.
 *
 * Only providers in REPLACING_PROVIDERS get a new server. A gpu-broker server that Paseo already
 * gives the session wins: an HTTP one just gains the headers, and a stdio one (`gpu-broker mcp`) is
 * left as is, since it reads Paseo's environment.
 */
export function withAttributedBroker(
  request: Pick<
    PluginSessionOpenRequest,
    "agentId" | "workspaceId" | "cwd" | "mcpServers" | "provider"
  >,
  brokerUrl: string,
): SessionMcpServers | null {
  const existing = request.mcpServers[BROKER_MCP_SERVER_NAME];
  // Adding headers to a server Paseo already passes can't duplicate it; adding a new one can.
  if (!existing && !REPLACING_PROVIDERS.has(request.provider)) {
    return null;
  }
  if (existing?.type === "stdio") {
    return null;
  }
  const headers = attributionHeaders(request);
  const server = existing
    ? { ...existing, headers: { ...existing.headers, ...headers } }
    : { type: "http" as const, url: `${brokerUrl.replace(/\/+$/, "")}/mcp`, headers };
  return { ...request.mcpServers, [BROKER_MCP_SERVER_NAME]: server };
}
