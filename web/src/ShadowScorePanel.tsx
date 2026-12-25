import React, { useEffect, useState } from 'react';
import { AlertTriangle } from 'lucide-react';
import { ApiError, ShadowReport, ShadowStatus, fetchShadowReport, fetchShadowStatus } from './api';

const PERIODS = [14, 28, 56];

const num = (v?: number | null) =>
  v == null ? '·' : v.toLocaleString('nl-NL', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const signed = (v: number) => (v > 0 ? '+' : '') + num(v);

const fmtDate = (iso?: string | null) =>
  iso ? new Date(iso).toLocaleString('nl-NL', { dateStyle: 'medium', timeStyle: 'short' }) : 'nog niet';

const LABELS: Record<string, string> = {
  nimble: 'bepaalt de score die je ziet',
  lengte: 'alleen de lengte van de samenvatting',
};

const variantLabel = (key: string) =>
  key.endsWith('-kwaliteit') ? 'dezelfde vraag als nimble'
    : key.endsWith('-persoonlijk') ? 'fijnere schaal, met je interesseprofiel'
      : '';

/** Vergelijking van nimble met de modellen die op de achtergrond meescoren
 *  (services/score_shadow.py). Alleen lezen: hier valt niets in te stellen. */
export const ShadowScorePanel = () => {
  const [status, setStatus] = useState<ShadowStatus | null>(null);
  const [report, setReport] = useState<ShadowReport | null>(null);
  const [days, setDays] = useState(28);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    fetchShadowStatus().then(setStatus).catch(() => setStatus(null));
  }, []);

  useEffect(() => {
    setLoading(true); setErr(null);
    fetchShadowReport(days)
      .then(setReport)
      .catch(e => setErr(e instanceof ApiError ? e.detail : String(e)))
      .finally(() => setLoading(false));
  }, [days]);

  const valued = report?.signals?.gewaardeerd;
  const verdict = (scorer: string): string => {
    const ci = valued?.by_scorer[scorer]?.ci_within_kind;
    if (!report || scorer === report.baseline || ci?.diff_lo == null || ci?.diff_hi == null) return '';
    const range = `${signed(ci.diff_lo)} tot ${signed(ci.diff_hi)}`;
    if (!report.enough) return range;
    if (ci.diff_lo > 0) return `${range}: beter dan nimble`;
    if (ci.diff_hi < 0) return `${range}: slechter dan nimble`;
    return `${range}: geen aantoonbaar verschil`;
  };

  return (
    <section className="mb-10 bg-brand-cream rounded-2xl border border-brand-ink/10 p-6 shadow-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-3 mb-1">
        <h2 className="font-display text-2xl text-brand-ink tracking-[-0.01em]">Schaduwmeting</h2>
        <div className="flex gap-1">
          {PERIODS.map(d => (
            <button key={d} onClick={() => setDays(d)}
              className={`px-2.5 py-1 rounded-lg text-[12px] transition ${d === days
                ? 'bg-brand-accent text-brand-cream' : 'text-brand-ink/60 hover:bg-brand-surface'}`}>
              {d} dagen
            </button>
          ))}
        </div>
      </div>
      <p className="text-[13px] text-brand-ink/60 mb-4 max-w-3xl">
        Het model {status?.model ?? 'in de schaduw'} scoort elk nieuw stuk mee. Die score staat alleen hier en verandert
        niets aan wat je in Stroom ziet. Het getal is de kans dat een stuk dat jij waardeerde hoger staat dan een
        ander stuk van dezelfde soort: 0,50 is gokken, 1,00 is altijd goed. Gewaardeerd is een duim op een les,
        bewaren voor later of een handmatige score van 7 of hoger.
      </p>

      {status && (
        <div className="text-[12px] text-brand-ink/60 space-y-1 mb-4">
          <div>
            {status.enabled
              ? <>Aan: elke {Math.round(status.interval_sec / 60)} minuten, stukken van de laatste {status.max_age_days} dagen. Laatste ronde: {fmtDate(status.last_run_at)}.</>
              : <>Uit: SHADOW_SCORER_URL is niet gezet.</>}
          </div>
          {status.counts.map(c => (
            <div key={c.variant}>
              {c.variant}: {c.scored} gescoord{c.errors ? `, ${c.errors} met een fout` : ''}, sinds {fmtDate(c.first_at)}
            </div>
          ))}
          {status.outage_since && (
            <div className="flex items-center gap-1.5 text-amber-700">
              <AlertTriangle size={13} />
              Meescoren lukt sinds {fmtDate(status.outage_since)} niet; de volgende ronde probeert het opnieuw.
              {status.last_result?.error && <span className="text-brand-ink/40"> ({status.last_result.error})</span>}
            </div>
          )}
        </div>
      )}

      {loading ? (
        <div className="text-brand-ink/40 italic text-sm">Rekenen…</div>
      ) : err ? (
        <div className="text-[12px] text-rose-600">{err}</div>
      ) : report && valued ? (
        <>
          <div className="overflow-x-auto">
            <table className="w-full text-[13px] text-brand-ink">
              <thead>
                <tr className="text-left font-mono text-[10px] uppercase tracking-[0.15em] text-brand-ink/50">
                  <th className="py-2 pr-4 font-normal">Scorer</th>
                  <th className="py-2 pr-4 font-normal">Binnen dezelfde soort</th>
                  <th className="py-2 pr-4 font-normal">Verschil met nimble</th>
                  <th className="py-2 pr-4 font-normal">Alles door elkaar</th>
                  <th className="py-2 font-normal">Handmatige scores</th>
                </tr>
              </thead>
              <tbody>
                {report.scorers.map(s => {
                  const r = valued.by_scorer[s];
                  const ci = r?.ci_within_kind;
                  return (
                    <tr key={s} className="border-t border-brand-ink/10 align-top">
                      <td className="py-2 pr-4">
                        <div>{s}</div>
                        <div className="text-[11px] text-brand-ink/45">{LABELS[s] ?? variantLabel(s)}</div>
                      </td>
                      <td className="py-2 pr-4 tabular-nums">
                        {num(r?.auc_within_kind)}
                        {ci && <span className="text-brand-ink/45"> ({num(ci.lo)} tot {num(ci.hi)})</span>}
                      </td>
                      <td className="py-2 pr-4 tabular-nums text-brand-ink/70">{verdict(s)}</td>
                      <td className="py-2 pr-4 tabular-nums">{num(r?.auc)}</td>
                      <td className="py-2 tabular-nums">{num(report.manual.by_scorer[s])}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <div className="mt-4 text-[12px] text-brand-ink/60 space-y-1 max-w-3xl">
            <div>
              {valued.positives} gewaardeerde stukken van {report.complete} die alle scorers hebben gezien
              ({report.signals.duim.positives} met een duim, {report.signals.bewaard.positives} bewaard).
              {' '}{report.enough
                ? 'Dat is genoeg om een verschil te kunnen zien.'
                : `Onder de ${report.min_positives} is een verschil tussen scorers ruis.`}
            </div>
            <div>
              Tussen haakjes staat het interval waarbinnen het getal met 95 procent zekerheid ligt. Stukken van de
              laatste {report.settle_days} dagen tellen nog niet mee: die heb je misschien nog niet gezien.
              Handmatige scores: samenhang met jouw cijfer over {report.manual.n} stukken, van -1 tot 1.
            </div>
            {Object.keys(report.kinds).length > 0 && (
              <div>
                Gewaardeerd per soort: {Object.entries(report.kinds).map(([k, v]) => `${k} ${v.positives} van ${v.items}`).join(', ')}.
              </div>
            )}
          </div>
        </>
      ) : (
        <div className="text-brand-ink/50 text-sm">
          Nog geen stukken die door alle scorers zijn gezien en ouder zijn dan {report?.settle_days ?? 2} dagen.
        </div>
      )}
    </section>
  );
};

export default ShadowScorePanel;
