import { useCallback, useEffect, useState } from 'react';
import { Activity, RefreshCw, ShieldCheck, TrendingDown, TrendingUp, Minus } from 'lucide-react';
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
