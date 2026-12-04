import { useCallback, useEffect, useState } from 'react';
import { Activity, RefreshCw, ShieldCheck, TrendingDown, TrendingUp, Minus, BrainCircuit, Clock3 } from 'lucide-react';
import { API_BASE_URL } from '../config';

type FrameReport = {
  timeframe: string;
  status: string;
  candles?: number;
  last_candle_timestamp?: number | null;
  last_close?: number;
  direction?: string;
  regime?: string;
  trend_strength?: string;
  macd_histogram?: number | null;
  adx14?: number | null;
  bollinger_width_pct?: number | null;
  atr_pct?: number;
  realised_volatility_pct?: number;
  volatility_regime?: string;
};

type PairReport = {
  pair: string;
  status: string;
  agreement?: string;
  research_note?: string;
  '15m'?: FrameReport;
  '1h'?: FrameReport;
  error?: string;
};

type QuantPayload = {
  generated_at: string;
  mode: string;
  execution_enabled: boolean;
  strategy_impact: string;
  provider: string;
  reports: PairReport[];
};

type MariPayload = {
  provider: string;
  enabled: boolean;
  configured: boolean;
  status: string;
  advisory_only: boolean;
  decision_authority: boolean;
  autopilot_coverage?: { eligible?: number; attempted?: number; available?: number; failed?: number; skipped?: number; scan_id?: string; markets?: Array<{ pair: string; status: string }> } | null;
  market_advisories?: Array<{ pair: string; status: string; advisory?: string; timestamp?: string }>;
  latest: { pair?: string; timestamp?: string; advisory: string } | null;
};

type MariAdvisory = {
  summary?: string;
  observations?: string[];
  risks?: string[];
  uncertainties?: string[];
};

const fmt = (value: number | null | undefined, digits = 2) =>
  typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '—';

const label = (value?: string) => value ? value.replaceAll('_', ' ') : '—';

function Metric({ name, value }: { name: string; value: string }) {
  return <div className="quant-metric"><span>{name}</span><strong>{value}</strong></div>;
}

function FrameCard({ frame, title }: { frame?: FrameReport; title: string }) {
  if (!frame || frame.status !== 'ready') {
    return <div className="quant-frame"><div className="quant-frame-title">{title}</div><div className="quant-empty">Waiting for 60 completed candles</div></div>;
  }
  return (
    <div className="quant-frame">
      <div className="quant-frame-title">{title} · {frame.candles} BARS</div>
      <Metric name="Direction" value={label(frame.direction)} />
      <Metric name="Regime" value={label(frame.regime)} />
      <Metric name="ADX 14" value={fmt(frame.adx14)} />
      <Metric name="MACD hist." value={fmt(frame.macd_histogram, 5)} />
      <Metric name="BB width" value={frame.bollinger_width_pct == null ? '—' : `${fmt(frame.bollinger_width_pct, 3)}%`} />
      <Metric name="ATR / price" value={frame.atr_pct == null ? '—' : `${fmt(frame.atr_pct, 3)}%`} />
      <Metric name="Realised vol." value={frame.realised_volatility_pct == null ? '—' : `${fmt(frame.realised_volatility_pct, 3)}%`} />
      <Metric name="Volatility" value={label(frame.volatility_regime)} />
    </div>
  );
}

function parseAdvisory(raw: string): MariAdvisory | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed as MariAdvisory;
  } catch {
    // Older or non-JSON advisory text is shown as a plain research note.
  }
  return null;
}

function MariIntelligence() {
  const [data, setData] = useState<MariPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const refresh = useCallback(async () => {
    setError('');
    try {
      const response = await fetch(`${API_BASE_URL}/api/trading/mari/status`);
      if (!response.ok) throw new Error(`Mari status returned ${response.status}`);
      setData(await response.json() as MariPayload);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Mari status is temporarily unavailable.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 15000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const statusLabel = data?.status === 'available' ? 'MARI ONLINE · ADVISORIES RECEIVED'
    : data?.status === 'partial' ? 'PARTIAL MARKET COVERAGE'
    : data?.status === 'advisory_failed' ? 'MARI REQUESTS FAILED'
    : data?.status === 'no_eligible_markets' ? 'NO ELIGIBLE MARKETS'
    : data?.status === 'awaiting_advisory' ? 'READY · AWAITING MARKET CYCLE'
    : data?.status === 'missing_configuration' ? 'CONFIGURATION REQUIRED'
    : data?.status === 'disabled' ? 'DISABLED BY CONFIGURATION'
    : 'CHECKING STATUS';
  const advisory = data?.latest ? parseAdvisory(data.latest.advisory) : null;

  return (
    <section className="mf-card" style={{ borderColor: '#c7d2fe', marginBottom: 14 }}>
      <div className="mf-section-bar" style={{ marginBottom: 12 }}>
        <div className="mf-section-title-left">
          <BrainCircuit size={17} />
          <span className="mf-card-heading">MARI INTELLIGENCE · RALION OS</span>
        </div>
        <button type="button" className="mf-pill-action" onClick={() => void refresh()} disabled={loading}>
          <RefreshCw size={12} style={{ marginRight: 5 }} /> {loading ? 'CHECKING' : 'REFRESH'}
        </button>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 9, flexWrap: 'wrap', marginBottom: 10 }}>
        <span className={`quant-pill ${data?.status === 'available' ? 'ready' : 'unavailable'}`}>{statusLabel}</span>
        <span style={{ color: 'var(--text-muted)', fontSize: 11, fontFamily: 'var(--font-mono)' }}>
          {data?.configured ? 'Server credentials detected' : 'Server credentials not detected'}
        </span>
      </div>

      <div className="quant-safety" style={{ marginBottom: 12 }}>
        <ShieldCheck size={15} />
        ADVISORY ONLY · DETERMINISTIC STRATEGY AND RISK ENGINE RETAIN FULL AUTHORITY · NO ORDER PERMISSIONS
      </div>
      {data?.autopilot_coverage && (
        <div className="quant-frame" style={{ marginBottom: 12 }}>
          <div className="quant-frame-title">LATEST AUTOPILOT MARI COVERAGE</div>
          <div className="quant-grid" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(105px, 1fr))' }}>
            <Metric name="Eligible" value={String(data.autopilot_coverage.eligible ?? 0)} />
            <Metric name="Attempted" value={String(data.autopilot_coverage.attempted ?? 0)} />
            <Metric name="Received" value={String(data.autopilot_coverage.available ?? 0)} />
            <Metric name="Failed" value={String(data.autopilot_coverage.failed ?? 0)} />
            <Metric name="Skipped" value={String(data.autopilot_coverage.skipped ?? 0)} />
          </div>
          <div className="quant-note">Coverage is measured per eligible market in one autopilot scan. Mari responses are stored independently from trade decisions.</div>
        </div>
      )}
      {!!data?.market_advisories?.length && (
        <div className="quant-frame" style={{ marginBottom: 12 }}>
          <div className="quant-frame-title">MARKETS IN LATEST MARI SCAN</div>
          <div className="quant-grid" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))' }}>
            {data.market_advisories.map((item) => (
              <div className="quant-metric" key={item.pair}>
                <span>{item.pair}</span>
                <strong>{label(item.status)}</strong>
              </div>
            ))}
          </div>
        </div>
      )}

      {data?.autopilot_coverage && (
        <div className="quant-grid" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(110px, 1fr))', marginBottom: 12 }}>
          {([
            ['ELIGIBLE', data.autopilot_coverage.eligible],
            ['ATTEMPTED', data.autopilot_coverage.attempted],
            ['AVAILABLE', data.autopilot_coverage.available],
            ['FAILED', data.autopilot_coverage.failed],
            ['SKIPPED', data.autopilot_coverage.skipped],
          ] as [string, number | undefined][]).map(([label, value]) => (
            <div className="quant-frame" key={label}><div className="quant-frame-title">{label}</div><strong>{value ?? 0}</strong></div>
          ))}
        </div>
      )}
      {data?.market_advisories?.length ? (
        <div className="quant-frame" style={{ marginBottom: 12 }}>
          <div className="quant-frame-title">LATEST AUTOPILOT MARKET COVERAGE</div>
          <div className="quant-grid" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(120px, 1fr))' }}>
            {data.market_advisories.map((item) => (
              <div className="quant-metric" key={item.pair}>
                <span>{item.pair}</span><strong>{label(item.status)}</strong>
              </div>
            ))}
          </div>
        </div>
      ) : null}
      {error && <div className="mf-banner err" role="alert">{error}</div>}
      {!error && !data?.latest && (
        <div className="quant-empty" style={{ padding: 16 }}>
          {data?.status === 'disabled'
            ? 'Mari advisory calls are currently disabled on the backend.'
            : data?.status === 'missing_configuration'
              ? 'The backend needs the Mari endpoint and server-side API key configured. No key is exposed to this dashboard.'
              : data?.status === 'awaiting_advisory'
                ? 'Mari is enabled and configured. Run a market scan to request the first advisory.'
                : loading ? 'Checking the Mari connection state…' : 'No successful Mari advisory has been recorded yet.'}
        </div>
      )}

      {data?.latest && (
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap', color: 'var(--text-muted)', fontSize: 11, fontFamily: 'var(--font-mono)', marginBottom: 10 }}>
            <span><Activity size={12} style={{ verticalAlign: 'middle', marginRight: 4 }} />{data.latest.pair || 'Market'}</span>
            <span><Clock3 size={12} style={{ verticalAlign: 'middle', marginRight: 4 }} />{data.latest.timestamp ? new Date(data.latest.timestamp).toLocaleString() : 'Timestamp unavailable'}</span>
          </div>
          {advisory ? (
            <>
              {advisory.summary && <p style={{ fontSize: 13, lineHeight: 1.6, fontWeight: 600, margin: '0 0 12px' }}>{advisory.summary}</p>}
              <div className="quant-grid" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))' }}>
                {([
                  ['OBSERVATIONS', advisory.observations],
                  ['RISKS', advisory.risks],
                  ['UNCERTAINTIES', advisory.uncertainties],
                ] as [string, string[] | undefined][]).map(([heading, items]) => (
                  <div className="quant-frame" key={heading}>
                    <div className="quant-frame-title">{heading}</div>
                    {items?.length ? <ul style={{ margin: 0, paddingLeft: 17, fontSize: 11, lineHeight: 1.6 }}>{items.map((item, index) => <li key={index}>{item}</li>)}</ul> : <div className="quant-note">No items supplied.</div>}
                  </div>
                ))}
              </div>
            </>
          ) : (
            <div style={{ whiteSpace: 'pre-wrap', fontSize: 12, lineHeight: 1.65 }}>{data.latest.advisory}</div>
          )}
        </div>
      )}
      <div className="quant-note" style={{ marginTop: 12 }}>
        Coverage reflects the latest autonomous paper-trading cycle and per-market advisory records. Mari research is context only; it cannot change BUY / SELL / HOLD, confidence, position sizing, stops, risk limits, or execution.
      </div>
    </section>
  );
}

export default function QuantIntelligence() {
  const [payload, setPayload] = useState<QuantPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const refresh = useCallback(async () => {
    setError('');
    try {
      const response = await fetch(`${API_BASE_URL}/api/trading/intelligence/quant`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || `Quant service returned ${response.status}`);
      setPayload(data as QuantPayload);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Quant intelligence is temporarily unavailable.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 60000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  return (
    <section className="quant-page">
      <MariIntelligence />
      <div className="mf-card quant-heading">
        <div>
          <div className="quant-title">Quant Intelligence</div>
          <div className="quant-subtitle">Deterministic market research · 15-minute and 1-hour completed candles</div>
        </div>
        <button type="button" className="mf-pill-action" onClick={() => void refresh()} disabled={loading}>
          <RefreshCw size={13} style={{ marginRight: 6 }} /> {loading ? 'UPDATING' : 'REFRESH'}
        </button>
      </div>

      <div className="quant-safety">
        <ShieldCheck size={15} />
        READ-ONLY RESEARCH · PAPER STRATEGY UNCHANGED · LIVE EXECUTION DISABLED
      </div>

      {error && <div className="mf-banner err" role="alert">{error}</div>}
      {loading && !payload && <div className="mf-card quant-empty">Loading completed market candles…</div>}

      <div className="quant-grid">
        {(payload?.reports || []).map((report) => (
          <article className="quant-asset" key={report.pair}>
            <div className="quant-asset-head">
              <div className="quant-pair">{report.pair}</div>
              <span className={`quant-pill ${report.status === 'ready' ? 'ready' : 'unavailable'}`}>{label(report.status)}</span>
            </div>
            {report.status === 'ready' ? (
              <>
                <div className="quant-timeframes">
                  <FrameCard frame={report['15m']} title="15 MIN" />
                  <FrameCard frame={report['1h']} title="1 HOUR" />
                </div>
                <div className="quant-note">
                  {report.agreement === 'aligned' ? <TrendingUp size={13} style={{ verticalAlign: 'middle', marginRight: 5 }} /> :
                    report.agreement === 'divergent' ? <TrendingDown size={13} style={{ verticalAlign: 'middle', marginRight: 5 }} /> :
                    <Minus size={13} style={{ verticalAlign: 'middle', marginRight: 5 }} />}
                  {report.research_note}
                </div>
              </>
            ) : (
              <div className="quant-empty">{report.error || 'Waiting for a fresh provider response and sufficient completed candles.'}</div>
            )}
          </article>
        ))}
      </div>

      <div className="mf-card">
        <div className="mf-section-title-left">
          <Activity size={15} />
          <span className="mf-card-heading">HOW TO READ THIS PANEL</span>
        </div>
        <div className="quant-note">
          ADX estimates trend strength, MACD histogram shows momentum direction, Bollinger width describes price compression or expansion, and realised volatility describes recent return variability. These are descriptive measurements, not probability estimates or trade signals. New indicators do not approve, reject, size, or execute trades.
        </div>
        <div className="quant-note">
          Provider: {payload?.provider || '—'} · Updated: {payload?.generated_at ? new Date(payload.generated_at).toLocaleString() : '—'} · Strategy impact: {payload?.strategy_impact || '—'}
        </div>
      </div>
    </section>
  );
}
