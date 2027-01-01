import { useEffect, useState } from 'react';
import { useDaemonEvent } from '../lib/daemonEvents';

type SteerMode = 'steer' | 'interrupt';

interface Props {
  /** Renders only if this profile's backend has a steer/interrupt setting. */
  activeProfile: string;
}

// Subtle barge-in chip — sits inside the input area.
// Click to toggle between steer (talking over a reply silences it; the work
// carries on and your words steer it) and interrupt (it stops the run too).
export const SteerModeChip = ({ activeProfile }: Props) => {
  const [mode, setMode] = useState<SteerMode>('steer');
  const [switching, setSwitching] = useState(false);

  const [supported, setSupported] = useState(false);

  useEffect(() => {
    let stale = false;
    fetch(`/api/steer-mode?profile=${encodeURIComponent(activeProfile)}`)
      .then((r) => r.json())
      .then((d: { mode?: SteerMode; supported?: boolean }) => {
        if (stale) return;
        if (d.mode) setMode(d.mode);
        setSupported(!!d.supported);
      })
      .catch(() => { if (!stale) setSupported(false); });
    return () => { stale = true; };
  }, [activeProfile]);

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
      ? 'Talking over it silences speech; work continues. Say "stop" to cancel. Click for interrupt.'
      : 'Talking over it stops the run. Click for steer.';

  return (
    <button
      onClick={toggle}
      data-testid="steer-mode"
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
