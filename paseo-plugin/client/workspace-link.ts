import type { PluginWorkspaceSnapshot } from "@getpaseo/plugin";
import type { GpuProcess } from "../shared/schema";

function normalizePath(p: string): string {
  return p.replace(/\/+$/, "");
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
  const cwd = proc.cwd ? normalizePath(proc.cwd) : "";

  if (cwd && wsDir) {
    if (cwd === wsDir || cwd.startsWith(`${wsDir}/`)) {
      return true;
    }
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
