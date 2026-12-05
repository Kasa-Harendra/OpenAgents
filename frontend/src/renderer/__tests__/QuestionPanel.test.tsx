import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import QuestionPanel from '../components/QuestionPanel';
import { useChatStore } from '../stores/chatStore';

describe('QuestionPanel', () => {
  const answerMock = vi.fn();

  beforeEach(() => {
    answerMock.mockReset();
    useChatStore.setState({ answerQuestion: answerMock } as any);
  });

  it('renders nothing when there are no pending questions', () => {
    const { container } = render(<QuestionPanel questions={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it('handles single-select radio option and submit', () => {
    render(
      <QuestionPanel
        questions={[
          {
            question_id: 'q-1',
            session_id: 'sess-1',
            agent_name: 'TerminalAgent',
            question: 'Which Wi-Fi network should I connect to?',
            options: [
              { id: 'HomeWiFi', label: 'HomeWiFi', description: 'WPA2 • Strong' },
              { id: 'GuestNet', label: 'GuestNet', description: 'Open' },
            ],
            multi_select: false,
            allow_custom: true,
          },
        ]}
      />
    );

    expect(screen.getByText('TerminalAgent asks')).toBeInTheDocument();
    expect(screen.getByText('Which Wi-Fi network should I connect to?')).toBeInTheDocument();
    expect(screen.getByText('WPA2 • Strong')).toBeInTheDocument();

    const submitBtn = screen.getByRole('button', { name: 'Submit' });
    expect(submitBtn).toBeDisabled();

    fireEvent.click(screen.getByRole('radio', { name: /HomeWiFi/i }));
    expect(submitBtn).not.toBeDisabled();
    fireEvent.click(submitBtn);

    expect(answerMock).toHaveBeenCalledWith('sess-1', 'q-1', ['HomeWiFi'], undefined);
  });

  it('handles multi-select checkboxes and submit', () => {
    render(
      <QuestionPanel
        questions={[
          {
            question_id: 'q-2',
            session_id: 'sess-1',
            agent_name: 'FileSystemAgent',
            question: 'Which files should I archive?',
            options: [
              { id: 'a.log', label: 'a.log' },
              { id: 'b.log', label: 'b.log' },
              { id: 'c.log', label: 'c.log' },
            ],
            multi_select: true,
            allow_custom: false,
          },
          {
            question_id: 'q-3',
            session_id: 'sess-1',
            question: 'Queued question',
            options: [],
            multi_select: false,
            allow_custom: true,
          },
        ]}
      />
    );

    expect(screen.getByText('(2 waiting)')).toBeInTheDocument();
    expect(screen.queryByLabelText('Custom answer')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('checkbox', { name: 'a.log' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'c.log' }));

    const submitBtn = screen.getByRole('button', { name: 'Submit Selected (2)' });
    fireEvent.click(submitBtn);

    expect(answerMock).toHaveBeenCalledWith('sess-1', 'q-2', ['a.log', 'c.log'], undefined);
  });

  it('handles custom text input submission', () => {
    render(
      <QuestionPanel
        questions={[
          {
            question_id: 'q-4',
            session_id: 'sess-1',
            question: 'Enter hidden SSID name:',
            options: [],
            multi_select: false,
            allow_custom: true,
          },
        ]}
      />
    );

    const input = screen.getByLabelText('Custom answer');
    fireEvent.change(input, { target: { value: 'SecretLab5G' } });
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));

    expect(answerMock).toHaveBeenCalledWith('sess-1', 'q-4', [], 'SecretLab5G');
  });
});
