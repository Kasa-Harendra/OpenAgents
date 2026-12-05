import React, { useMemo, useState } from 'react';
import { Trash2, FilePenLine, Wrench, FileText, Terminal, ChevronDown, ChevronRight } from 'lucide-react';
import { PendingApproval, useChatStore } from '../stores/chatStore';

interface ToolApprovalPanelProps {
  approvals: PendingApproval[];
}

interface FriendlySummary {
  title: string;
  subtitle: string;
  items: { primary: string; secondary?: string }[];
  kind: 'delete' | 'file' | 'command' | 'generic';
}

function buildFriendlySummary(approval: PendingApproval): FriendlySummary {
  const tool = approval.tool_name;
  let parsed: Record<string, any> | null = null;
  if (approval.tool_input) {
    try {
      const candidate = JSON.parse(approval.tool_input);
      if (candidate && typeof candidate === 'object') {
        parsed = candidate;
      }
    } catch {
      parsed = null;
    }
  }

  const formatPathItem = (rawPath: string) => {
    const normalized = rawPath.replace(/\\/g, '/');
    const parts = normalized.split('/').filter(Boolean);
    const name = parts.pop() || rawPath;
    const parent = parts.length > 0 ? parts.join('/') : undefined;
    return { primary: name, secondary: parent ? `/${parent}` : undefined };
  };

  if (tool === 'delete_bulk' || tool === 'delete_directory') {
    const rawPaths: string[] = [];
    if (parsed) {
      if (Array.isArray(parsed.paths)) {
        rawPaths.push(...parsed.paths.map(String));
      } else if (typeof parsed.path === 'string') {
        rawPaths.push(parsed.path);
      }
    }
    return {
      title: 'Confirm deletion',
      subtitle: 'The assistant wants to delete the following:',
      items:
        rawPaths.length > 0
          ? rawPaths.map(formatPathItem)
          : [{ primary: approval.tool_input }],
      kind: 'delete',
    };
  }

  if (
    tool === 'run_macos_command' ||
    tool === 'run_windows_command' ||
    tool === 'run_linux_command'
  ) {
    const cmds: string[] = [];
    if (parsed) {
      if (Array.isArray(parsed.commands)) {
        cmds.push(...parsed.commands.map(String));
      } else if (typeof parsed.commands === 'string') {
        cmds.push(parsed.commands);
      }
    }
    return {
      title: 'Confirm command',
      subtitle: 'The assistant wants to run this command on your computer:',
      items:
        cmds.length > 0
          ? cmds.map((c) => ({ primary: c }))
          : [{ primary: approval.tool_input }],
      kind: 'command',
    };
  }

  if (
    tool === 'write_file' ||
    tool === 'write-file' ||
    tool === 'create_bulk' ||
    tool === 'create_directory' ||
    tool === 'copy_file' ||
    tool === 'move_bulk' ||
    tool === 'rename_bulk'
  ) {
    const rawPaths: string[] = [];
    if (parsed) {
      for (const key of ['path', 'src', 'dst', 'source', 'destination']) {
        if (typeof parsed[key] === 'string') rawPaths.push(parsed[key]);
      }
      if (Array.isArray(parsed.paths)) rawPaths.push(...parsed.paths.map(String));
      if (Array.isArray(parsed.output_paths)) rawPaths.push(...parsed.output_paths.map(String));
    }
    return {
      title: 'Confirm file change',
      subtitle: 'The assistant wants to modify files outside your selected folder:',
      items:
        rawPaths.length > 0
          ? rawPaths.map(formatPathItem)
          : [{ primary: approval.tool_input }],
      kind: 'delete',
    };
  }

  const readableTool = tool.replace(/__/g, ': ').replace(/[_-]+/g, ' ');
  return {
    title: 'Permission needed',
    subtitle: `The assistant wants to perform: ${readableTool}`,
    items: approval.tool_input ? [{ primary: approval.tool_input }] : [],
    kind: 'generic',
  };
}

const ToolApprovalPanel: React.FC<ToolApprovalPanelProps> = ({ approvals }) => {
  const respondToApproval = useChatStore((state) => state.respondToApproval);
  const [rememberForSession, setRememberForSession] = useState(false);
  const [showDetails, setShowDetails] = useState(false);

  const current = approvals && approvals.length > 0 ? approvals[0] : null;
  const summary = useMemo(
    () => (current ? buildFriendlySummary(current) : null),
    [current]
  );

  if (!current || !summary) {
    return null;
  }

  const handleDecision = (approved: boolean) => {
    respondToApproval(
      current.session_id,
      current.approval_id,
      approved,
      approved ? rememberForSession : false
    );
    setRememberForSession(false);
    setShowDetails(false);
  };

  const HeaderIcon =
    summary.kind === 'delete'
      ? Trash2
      : summary.kind === 'command'
      ? Terminal
      : summary.kind === 'file'
      ? FilePenLine
      : Wrench;

  return (
    <div
      role="alertdialog"
      aria-label={summary.title}
      className="w-full rounded-2xl border border-border bg-card/95 p-4 shadow-xl backdrop-blur-xl transition-all"
    >
      <div className="flex flex-col gap-3">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-start gap-3">
            <div className="p-2 rounded-xl bg-muted text-muted-foreground shrink-0 mt-0.5">
              <HeaderIcon className="w-4 h-4" />
            </div>
            <div className="space-y-0.5">
              <div className="flex items-center gap-2">
                <span className="text-sm font-medium text-foreground">
                  {summary.title}
                </span>
                {approvals.length > 1 && (
                  <span className="text-xs text-muted-foreground">
                    ({approvals.length} waiting)
                  </span>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{summary.subtitle}</p>
            </div>
          </div>

          {current.tool_input && (
            <button
              type="button"
              onClick={() => setShowDetails((v) => !v)}
              className="inline-flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground transition-colors shrink-0 cursor-pointer"
            >
              {showDetails ? (
                <ChevronDown className="w-3.5 h-3.5" />
              ) : (
                <ChevronRight className="w-3.5 h-3.5" />
              )}
              <span>Details</span>
            </button>
          )}
        </div>

        {summary.items.length > 0 && (
          <div className="rounded-xl border border-border bg-muted/40 px-3 py-2 space-y-1.5 max-h-32 overflow-y-auto">
            {summary.items.map((item, idx) => (
              <div key={idx} className="flex items-start gap-2 text-xs">
                {summary.kind === 'command' ? (
                  <Terminal className="w-3.5 h-3.5 text-muted-foreground shrink-0 mt-0.5" />
                ) : (
                  <FileText className="w-3.5 h-3.5 text-muted-foreground shrink-0 mt-0.5" />
                )}
                <div className="min-w-0">
                  <div
                    className={
                      summary.kind === 'command'
                        ? 'font-mono text-foreground break-all'
                        : 'font-medium text-foreground break-all'
                    }
                  >
                    {item.primary}
                  </div>
                  {item.secondary && (
                    <div className="text-[11px] text-muted-foreground truncate">
                      {item.secondary}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}

        {showDetails && current.tool_input && (
          <pre className="rounded-xl border border-border bg-background/70 p-2.5 text-[11px] font-mono text-muted-foreground whitespace-pre-wrap break-all max-h-24 overflow-y-auto">
            {current.tool_input}
          </pre>
        )}

        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pt-0.5">
          <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer select-none">
            <input
              type="checkbox"
              checked={rememberForSession}
              onChange={(e) => setRememberForSession(e.target.checked)}
              className="rounded border-border text-primary focus:ring-primary"
            />
            <span>Always allow this action in this chat</span>
          </label>

          <div className="flex items-center gap-2 self-end sm:self-auto">
            <button
              type="button"
              onClick={() => handleDecision(false)}
              className="px-3.5 py-1.5 rounded-xl text-xs font-medium border border-border bg-secondary text-foreground hover:bg-secondary/80 transition-colors cursor-pointer"
            >
              Don&apos;t Allow
            </button>
            <button
              type="button"
              onClick={() => handleDecision(true)}
              className="px-4 py-1.5 rounded-xl text-xs font-medium bg-primary text-primary-foreground hover:bg-primary/90 transition-colors cursor-pointer"
            >
              Allow
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default ToolApprovalPanel;
