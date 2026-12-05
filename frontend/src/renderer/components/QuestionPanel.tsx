import React, { useEffect, useState } from 'react';
import { HelpCircle, Check, Send } from 'lucide-react';
import { PendingQuestion, useChatStore } from '../stores/chatStore';
import { cn } from '../lib/utils';

interface QuestionPanelProps {
  questions: PendingQuestion[];
}

const QuestionPanel: React.FC<QuestionPanelProps> = ({ questions }) => {
  const answerQuestion = useChatStore((state) => state.answerQuestion);
  const current = questions && questions.length > 0 ? questions[0] : null;

  const [selected, setSelected] = useState<string[]>([]);
  const [customText, setCustomText] = useState('');

  useEffect(() => {
    setSelected([]);
    setCustomText('');
  }, [current?.question_id]);

  if (!current) {
    return null;
  }

  const toggleOption = (optionLabel: string) => {
    if (current.multi_select) {
      setSelected((prev) =>
        prev.includes(optionLabel)
          ? prev.filter((item) => item !== optionLabel)
          : [...prev, optionLabel]
      );
    } else {
      setSelected([optionLabel]);
      setCustomText('');
    }
  };

  const handleCustomTextChange = (value: string) => {
    setCustomText(value);
    if (!current.multi_select && value.trim().length > 0) {
      setSelected([]);
    }
  };

  const canSubmit = selected.length > 0 || (current.allow_custom && customText.trim().length > 0);

  const handleSubmit = (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!canSubmit) return;
    answerQuestion(
      current.session_id,
      current.question_id,
      selected,
      current.allow_custom && customText.trim() ? customText.trim() : undefined
    );
    setSelected([]);
    setCustomText('');
  };

  return (
    <div
      role="dialog"
      aria-label="Clarification needed"
      className="w-full rounded-2xl border border-border bg-card/95 p-4 shadow-xl backdrop-blur-xl transition-all"
    >
      <form onSubmit={handleSubmit} className="flex flex-col gap-3">
        <div className="flex items-start gap-3">
          <div className="p-2 rounded-xl bg-primary/10 text-primary shrink-0 mt-0.5">
            <HelpCircle className="w-4 h-4" />
          </div>
          <div className="space-y-0.5 min-w-0 flex-1">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-sm font-medium text-foreground">
                {current.agent_name ? `${current.agent_name} asks` : 'Clarification needed'}
              </span>
              {questions.length > 1 && (
                <span className="text-xs text-muted-foreground">
                  ({questions.length} waiting)
                </span>
              )}
            </div>
            <p className="text-xs text-foreground/90 leading-relaxed">{current.question}</p>
          </div>
        </div>

        {current.options.length > 0 && (
          <div
            className="grid grid-cols-1 sm:grid-cols-2 gap-2 max-h-44 overflow-y-auto pr-0.5"
            role={current.multi_select ? 'group' : 'radiogroup'}
            aria-label={current.question}
          >
            {current.options.map((opt) => {
              const isSelected = selected.includes(opt.label);
              return (
                <button
                  key={opt.id}
                  type="button"
                  role={current.multi_select ? 'checkbox' : 'radio'}
                  aria-checked={isSelected}
                  onClick={() => toggleOption(opt.label)}
                  className={cn(
                    'flex items-start gap-2.5 text-left rounded-xl border px-3 py-2 text-xs transition-all cursor-pointer',
                    isSelected
                      ? 'border-primary bg-primary/10 text-foreground ring-1 ring-primary/30'
                      : 'border-border bg-muted/40 text-foreground hover:bg-muted/70'
                  )}
                >
                  <span
                    className={cn(
                      'mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center border transition-colors',
                      current.multi_select ? 'rounded' : 'rounded-full',
                      isSelected
                        ? 'border-primary bg-primary text-primary-foreground'
                        : 'border-muted-foreground/40 bg-background'
                    )}
                  >
                    {isSelected && <Check className="w-2.5 h-2.5" />}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block font-medium break-words">{opt.label}</span>
                    {opt.description && (
                      <span className="block text-[11px] text-muted-foreground mt-0.5 break-words">
                        {opt.description}
                      </span>
                    )}
                  </span>
                </button>
              );
            })}
          </div>
        )}

        <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2 pt-0.5">
          {current.allow_custom && (
            <input
              type="text"
              value={customText}
              onChange={(e) => handleCustomTextChange(e.target.value)}
              placeholder={
                current.options.length > 0
                  ? 'Or type a custom answer...'
                  : 'Type your answer...'
              }
              aria-label="Custom answer"
              className="flex-1 rounded-xl border border-border bg-background/80 px-3 py-1.5 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-primary/40"
            />
          )}

          <button
            type="submit"
            disabled={!canSubmit}
            className={cn(
              'inline-flex items-center justify-center gap-1.5 px-4 py-1.5 rounded-xl text-xs font-medium transition-colors shrink-0',
              canSubmit
                ? 'bg-primary text-primary-foreground hover:bg-primary/90 cursor-pointer'
                : 'bg-muted text-muted-foreground cursor-not-allowed'
            )}
          >
            <Send className="w-3.5 h-3.5" />
            <span>
              {current.multi_select && selected.length > 0
                ? `Submit Selected (${selected.length})`
                : 'Submit'}
            </span>
          </button>
        </div>
      </form>
    </div>
  );
};

export default QuestionPanel;
