// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, Root } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { ResearchPage } from './ResearchPage';
import { fetchResearchRun, setResearchHindsight } from './api';
vi.mock('./api', async (orig) => ({
  ...Object.fromEntries(Object.entries(await orig<Record<string, unknown>>()).map(([k, v]) => [k, typeof v === 'function' ? vi.fn() : v])),
}));
vi.mock('./GlobalAudioContext', () => ({ useGlobalAudio: () => ({ currentTrack: null, isPlaying: false }) }));

let host: HTMLDivElement, root: Root;
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });
const button = () => Array.from(host.querySelectorAll('button')).find(b => b.textContent?.includes('uiten Hindsight'))!;

it('laat een dossier buiten Hindsight en weer toe, en toont een fout', async () => {
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
  const run = {
    id: 'd1', status: 'done', question: 'Vraag', title: 'Titel', plan: null, sources: [], followups: [],
    report: '# Titel', hindsight: true, critique: null, models: {}, stats: {}, progress: {},
  };
  vi.mocked(fetchResearchRun).mockImplementation(async () => ({ ...run }) as any);
  vi.mocked(setResearchHindsight).mockImplementation(async (_id, include) => { run.hindsight = include; });
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
  await act(async () => root.render(<ResearchPage runId="d1" onOpenRun={() => {}} onBack={() => {}} onOpenItem={() => {}} />));

  expect(button().textContent).toContain('Laat buiten Hindsight');
  await act(async () => button().click());
  expect(setResearchHindsight).toHaveBeenLastCalledWith('d1', false);
  expect(button().getAttribute('aria-pressed')).toBe('true');
  expect(host.querySelector('[role=status]')!.textContent).toContain('Blijft buiten Hindsight');

  vi.mocked(setResearchHindsight).mockRejectedValueOnce(new Error('offline'));
  await act(async () => button().click());
  expect(button().getAttribute('aria-pressed')).toBe('true');
  expect(host.querySelector('[role=status]')!.textContent).toContain('offline');

  await act(async () => button().click());
  expect(setResearchHindsight).toHaveBeenLastCalledWith('d1', true);
  expect(button().getAttribute('aria-pressed')).toBe('false');
});
