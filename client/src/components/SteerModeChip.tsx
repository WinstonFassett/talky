import { useState } from 'react';
import { useDaemonEvent } from '../lib/daemonEvents';

type SteerMode = 'steer' | 'interrupt';

interface Props {
  /** Only render for profiles with a steer/interrupt setting. */
  activeProfile: string;
}

// Subtle barge-in chip — sits inside the input area.
// Click to toggle between steer (inject after current tool batch)
// and interrupt (hard-stop immediately).
export const SteerModeChip = ({ activeProfile }: Props) => {
  const [mode, setMode] = useState<SteerMode>('steer');
  const [switching, setSwitching] = useState(false);

  const supported = activeProfile === 'hermes' || activeProfile === 't3';

  useDaemonEvent('init', (data: { steerMode?: SteerMode }) => {
    if (data?.steerMode) setMode(data.steerMode);
  });
  useDaemonEvent('steerModeChanged', (data: { mode?: SteerMode }) => {
    if (data?.mode) setMode(data.mode);
  });

  if (!supported) return null;

  const toggle = async () => {
    if (switching) return;
    const next: SteerMode = mode === 'steer' ? 'interrupt' : 'steer';
    setSwitching(true);
    try {
      await fetch('/api/steer-mode', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: next }),
      });
    } catch { /* ignore */ } finally {
      setSwitching(false);
    }
  };

  const title =
    mode === 'steer'
      ? 'Barge-in: gently steer mid-response — click to switch to interrupt'
      : 'Barge-in: cut off immediately — click to switch to steer';

  return (
    <button
      onClick={toggle}
      title={title}
      disabled={switching}
      className="font-mono text-[10px] font-semibold tracking-widest uppercase transition-colors px-2 h-[26px] rounded shrink-0"
      style={{
        backgroundColor: 'var(--color-panel-3, var(--color-muted))',
        border: '1px solid var(--color-border-soft, var(--color-border))',
        color: 'var(--color-text-dim, var(--color-muted-foreground))',
      }}
    >
      {mode}
    </button>
  );
};
