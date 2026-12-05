import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import ToolApprovalPanel from '../components/ToolApprovalPanel';
import { useChatStore } from '../stores/chatStore';

describe('ToolApprovalPanel', () => {
  const respondMock = vi.fn();

  beforeEach(() => {
    respondMock.mockReset();
    useChatStore.setState({ respondToApproval: respondMock } as any);
  });

  it('renders nothing when there are no pending approvals', () => {
    const { container } = render(<ToolApprovalPanel approvals={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it('renders friendly command summary and handles Allow with session remember', () => {
    render(
      <ToolApprovalPanel
        approvals={[
          {
            approval_id: 'appr-1',
            session_id: 'sess-1',
            agent_name: 'TerminalAgent',
            tool_name: 'run_macos_command',
            tool_input: '{"commands": ["rm -rf ./tmp"]}',
            risk_level: 'high',
            reason: 'Shell command contains potentially destructive operations.',
            preset: 'workspace-write',
          },
        ]}
      />
    );

    expect(screen.getByText('Confirm command')).toBeInTheDocument();
    expect(screen.getByText('rm -rf ./tmp')).toBeInTheDocument();

    const checkbox = screen.getByRole('checkbox');
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole('button', { name: 'Allow' }));

    expect(respondMock).toHaveBeenCalledWith('sess-1', 'appr-1', true, true);
  });

  it("renders friendly file deletion summary and handles Don't Allow", () => {
    render(
      <ToolApprovalPanel
        approvals={[
          {
            approval_id: 'appr-2',
            session_id: 'sess-1',
            agent_name: 'FileSystemAgent',
            tool_name: 'delete_bulk',
            tool_input: '{"paths": ["/Users/demo/Documents/Exams/BDA.pdf"]}',
            risk_level: 'high',
            reason: 'Destructive tool requires user approval.',
            preset: 'workspace-write',
          },
        ]}
      />
    );

    expect(screen.getByText('Confirm deletion')).toBeInTheDocument();
    expect(screen.getByText('BDA.pdf')).toBeInTheDocument();
    expect(screen.getByText('/Users/demo/Documents/Exams')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: "Don't Allow" }));
    expect(respondMock).toHaveBeenCalledWith('sess-1', 'appr-2', false, false);
  });
});
