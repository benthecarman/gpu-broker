import type { PluginWorkspaceSnapshot } from "@getpaseo/plugin";
import type { GpuLease, GpuProcess } from "../shared/schema";

function normalizePath(p: string): string {
  return p.replace(/\/+$/, "");
}

/** True when `path` is `dir` or inside it. */
function isWithin(path: string, dir: string): boolean {
  const p = normalizePath(path);
  const d = normalizePath(dir);
  return Boolean(p && d) && (p === d || p.startsWith(`${d}/`));
}

/**
 * Matches a gpu-broker process (using its cwd or `paseo:<project>/<worktree>` label) to a Paseo
 * workspace snapshot so clicking the process in the popover can jump straight to that workspace.
 */
export function matchesProcessWorkspace(
  proc: Pick<GpuProcess, "cwd" | "label">,
  workspace: Pick<PluginWorkspaceSnapshot, "directory" | "name" | "projectId">,
): boolean {
  const wsDir = workspace.directory ? normalizePath(workspace.directory) : "";

  if (proc.cwd && isWithin(proc.cwd, wsDir)) {
    return true;
  }

  const labelMatch = /^paseo:([^/]+)\/([^/]+)$/.exec(proc.label.trim());
  if (labelMatch) {
    const [, projToken, worktreeName] = labelMatch;
    if (wsDir && (wsDir.endsWith(`/${projToken}/${worktreeName}`) || wsDir.includes(`/${projToken}/${worktreeName}/`))) {
      return true;
    }
    if (workspace.name === worktreeName && (!workspace.projectId || workspace.projectId === projToken)) {
      return true;
    }
  }

  return false;
}

/** Builds a navigable in-app `paseo://` link for a workspace. */
export function buildWorkspaceLink(hostId: string, workspaceId: string): string {
  return `paseo://h/${encodeURIComponent(hostId)}/workspace/${encodeURIComponent(workspaceId)}`;
}

/** Builds a navigable in-app `paseo://` link that opens an agent in its workspace. */
export function buildAgentLink(hostId: string, agentId: string): string {
  return `paseo://h/${encodeURIComponent(hostId)}/agent/${encodeURIComponent(agentId)}`;
}

type LeaseAttribution = Pick<GpuLease, "paseoAgentId" | "paseoWorkspaceId" | "cwd">;

/** True when the broker knows which Paseo agent, workspace, or directory took the lease. */
export function isAttributed(lease: LeaseAttribution): boolean {
  return Boolean(lease.paseoAgentId || lease.paseoWorkspaceId || lease.cwd);
}

/**
 * Matches a lease to the workspace that took it, from the attribution the broker recorded: the
 * Paseo workspace id, or else the caller's working directory.
 */
export function matchesLeaseWorkspace(
  lease: LeaseAttribution,
  workspace: Pick<PluginWorkspaceSnapshot, "id" | "directory">,
): boolean {
  if (lease.paseoWorkspaceId) {
    return workspace.id === lease.paseoWorkspaceId;
  }
  return Boolean(lease.cwd && workspace.directory && isWithin(lease.cwd, workspace.directory));
}

function normalizeName(name: string | null | undefined): string {
  return (name ?? "").trim().toLowerCase();
}

/**
 * Fallback for leases with no attribution (older agents, other MCP clients): the free-text holder
 * names a workspace. Only meaningful when exactly one workspace matches; callers check that.
 */
export function matchesLeaseHolder(
  lease: Pick<GpuLease, "holder"> & LeaseAttribution,
  workspace: Pick<PluginWorkspaceSnapshot, "name" | "title">,
): boolean {
  if (isAttributed(lease)) return false;
  const holder = normalizeName(lease.holder);
  if (!holder) return false;
  return normalizeName(workspace.name) === holder || normalizeName(workspace.title) === holder;
}

/**
 * The lease a GPU process runs under, when that is the only reading: the device's only lease, or
 * among shared leases the one whose directory holds the process. Docker jobs have no cwd, so on a
 * shared device they stay unlinked rather than guess. Idle services and processes that were
 * already running when the lease was granted belong to nobody's lease.
 */
export function leaseForProcess<Lease extends GpuLease>(
  proc: Pick<GpuProcess, "cwd" | "idleService" | "beforeLease">,
  leases: readonly Lease[],
): Lease | null {
  if (proc.idleService || proc.beforeLease || leases.length === 0) return null;
  if (leases.length === 1) return leases[0];
  if (!proc.cwd) return null;
  const cwd = proc.cwd;
  const holders = leases.filter((l) => l.cwd && isWithin(cwd, l.cwd));
  return holders.length === 1 ? holders[0] : null;
}
