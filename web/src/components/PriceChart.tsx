import { useEffect, useRef, useState } from "react";
import { ColorType, CrosshairMode, LineStyle, createChart,
  type IChartApi, type IPriceLine, type ISeriesApi, type SeriesMarker, type Time, type UTCTimestamp } from "lightweight-charts";
import { api } from "../api";
import { price } from "../format";
import { Ic } from "./Icons";

type Candle = [number, number, number, number, number, number];   // t, o, h, l, c, v
const INTERVALS = ["1m", "5m", "15m", "1h", "4h", "1d", "1w"] as const;
const RANGES = [["1D", "15m"], ["1W", "1h"], ["3M", "4h"], ["6M", "1d"], ["1Y", "1d"], ["ALL", "1w"]] as const;
const STEP: Record<string, number> = { "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800 };

const css = (v: string) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

// Times in the viewer's own timezone (lightweight-charts shows UTC by default).
const d = (t: Time) => new Date((t as number) * 1000);
const fmt = (o: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat(undefined, o);
const F = {
  hover: fmt({ weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }),
  hoverDay: fmt({ weekday: "short", day: "numeric", month: "short", year: "numeric" }),
  hm: fmt({ hour: "2-digit", minute: "2-digit" }),
  dm: fmt({ day: "numeric", month: "short" }),
  my: fmt({ month: "short", year: "numeric" }),
  y: fmt({ year: "numeric" }),
};

export type ChartLine = { price: number; title: string; color: string };
export type ChartMark = { t: number; side: "buy" | "sell" };

/** Range that shows a moment `t` (unix s) with some context. */
export function rangeFor(t: number): string {
  const age = Date.now() / 1000 - t;
  return age < 20 * 3600 ? "1D" : age < 6 * 86400 ? "1W" : age < 80 * 86400 ? "3M" : age < 170 * 86400 ? "6M" : "1Y";
}

/** Candles (or a line) for one asset, with the live price folded into the last bar.
 *  Optional horizontal lines (entry, liquidation) and B/S markers at fill times. */
export function PriceChart({ asset, live, lines, marks, initialRange, compact }:
  { asset: string; live: number | null; lines?: ChartLine[]; marks?: ChartMark[]; initialRange?: string; compact?: boolean }) {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | ISeriesApi<"Area"> | null>(null);
  const last = useRef<Candle | null>(null);
  const data = useRef<Candle[]>([]);           // every candle on the chart, oldest first
  const older = useRef<{ busy: boolean; done: boolean }>({ busy: false, done: false });
  const r0 = RANGES.find(r => r[0] === initialRange) ?? RANGES[0];
  const [range, setRange] = useState<string>(r0[0]);
  const [interval, setInterval_] = useState<string>(r0[1]);
  const ivl = useRef(interval); ivl.current = interval;
  const drawn = useRef<IPriceLine[]>([]);
  const [line, setLine] = useState(false);
  const [menu, setMenu] = useState(false);
  const [state, setState] = useState<"loading" | "ok" | "empty" | "error">("loading");
  const [loaded, setLoaded] = useState(0);

  // chart + series
  useEffect(() => {
    if (!el.current) return;
    const up = css("--up"), down = css("--down"), muted = css("--muted");
    const c = createChart(el.current, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: muted,
        fontFamily: "IBM Plex Mono, ui-monospace, monospace", fontSize: 12, attributionLogo: false } as any,
      grid: { vertLines: { visible: false }, horzLines: { visible: false } },
      rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.12, bottom: 0.08 } },
      timeScale: { borderVisible: false, visible: true, rightOffset: 6, timeVisible: true, secondsVisible: false,
        // TickMarkType: 0 year, 1 month, 2 day of month, 3 time, 4 time with seconds
        tickMarkFormatter: (t: Time, type: number) => type === 0 ? F.y.format(d(t))
          : type === 1 ? F.my.format(d(t)) : type === 2 ? F.dm.format(d(t)) : F.hm.format(d(t)) },
      localization: { timeFormatter: (t: Time) => (STEP[ivl.current] >= 86400 ? F.hoverDay : F.hover).format(d(t)) },
      crosshair: { mode: CrosshairMode.Magnet,
        vertLine: { color: "#12121255", labelBackgroundColor: "#121212" },
        horzLine: { color: "#12121255", labelBackgroundColor: "#121212" } },
      handleScale: { axisPressedMouseMove: false, mouseWheel: false, pinch: true },
      handleScroll: { vertTouchDrag: false },
    });
    const s = line
      ? c.addAreaSeries({ lineColor: up, topColor: up + "40", bottomColor: up + "00", lineWidth: 2,
          priceLineStyle: LineStyle.Dashed, priceLineColor: up, crosshairMarkerRadius: 4 })
      : c.addCandlestickSeries({ upColor: up, downColor: down, wickUpColor: up, wickDownColor: down,
          borderVisible: false, priceLineStyle: LineStyle.Dashed, priceLineColor: up });
    s.applyOptions({ priceFormat: { type: "custom", formatter: (p: number) => "$" + price(p), minMove: 1e-8 } });
    chart.current = c; series.current = s;
    return () => { c.remove(); chart.current = null; series.current = null; };
  }, [line]);

  // history: the selected range first; the tail refreshes every 30 s
  const draw = (cs: Candle[]) => {
    if (line) (series.current as ISeriesApi<"Area">).setData(cs.map(c => ({ time: c[0] as UTCTimestamp, value: c[4] })));
    else (series.current as ISeriesApi<"Candlestick">).setData(cs.map(c =>
      ({ time: c[0] as UTCTimestamp, open: c[1], high: c[2], low: c[3], close: c[4] })));
  };
  useEffect(() => {
    let stop = false;
    const load = async (first: boolean) => {
      if (first) setState("loading");
      try {
        const d = await api<{ candles: Candle[] }>(`/candles/${encodeURIComponent(asset)}?interval=${interval}&range=${range}`);
        if (stop || !series.current) return;
        const cs = d.candles;
        if (first) {
          data.current = cs; older.current = { busy: false, done: false };
          draw(cs);
          chart.current?.timeScale().fitContent();
        } else if (cs.length) {
          // keep scrolled-back history: replace only the overlapping tail
          const from = cs[0][0];
          const keep = data.current.filter(c => c[0] < from);
          data.current = [...keep, ...cs];
          const lr = chart.current?.timeScale().getVisibleLogicalRange();
          draw(data.current);
          if (lr) chart.current?.timeScale().setVisibleLogicalRange(lr);
        }
        last.current = data.current.at(-1) ?? null;
        setState(data.current.length ? "ok" : "empty");
        setLoaded(v => v + 1);
      } catch { if (!stop && first) setState("error"); }
    };
    load(true);
    const t = setInterval(() => load(false), 30000);
    return () => { stop = true; clearInterval(t); };
  }, [asset, interval, range, line]);

  // dragging back past the oldest candle loads the page before it
  useEffect(() => {
    const c = chart.current;
    if (!c) return;
    const onRange = async (lr: { from: number; to: number } | null) => {
      const o = older.current;
      if (!lr || lr.from > 10 || o.busy || o.done || !data.current.length || !series.current) return;
      o.busy = true;
      try {
        const oldest = data.current[0][0];
        const d = await api<{ candles: Candle[] }>(
          `/candles/${encodeURIComponent(asset)}?interval=${interval}&range=${range}&before=${oldest}`);
        const add = d.candles.filter(x => x[0] < oldest);
        if (!add.length) { o.done = true; return; }
        if (chart.current !== c || data.current[0]?.[0] !== oldest) return;   // reloaded meanwhile
        const cur = c.timeScale().getVisibleLogicalRange();
        data.current = [...add, ...data.current];
        draw(data.current);
        if (cur) c.timeScale().setVisibleLogicalRange({ from: cur.from + add.length, to: cur.to + add.length });
        setLoaded(v => v + 1);
      } catch { /* try again on the next drag */ } finally { o.busy = false; }
    };
    c.timeScale().subscribeVisibleLogicalRangeChange(onRange);
    return () => { try { c.timeScale().unsubscribeVisibleLogicalRangeChange(onRange); } catch { /* removed */ } };
  }, [asset, interval, range, line]);

  // entry / liquidation lines and B/S markers
  useEffect(() => {
    const s = series.current;
    if (!s) return;
    drawn.current.forEach(l => { try { s.removePriceLine(l); } catch { /* series replaced */ } });
    drawn.current = (lines ?? []).filter(l => l.price > 0).map(l => s.createPriceLine({
      price: l.price, color: l.color, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title: l.title }));
    const step = STEP[interval];
    const ms: SeriesMarker<Time>[] = (marks ?? []).map(m => ({
      time: (Math.floor(m.t / step) * step) as UTCTimestamp,
      position: m.side === "buy" ? "belowBar" : "aboveBar", shape: "circle",
      color: m.side === "buy" ? css("--up") : css("--down"), text: m.side === "buy" ? "B" : "S", size: 2 }));
    ms.sort((a, b) => (a.time as number) - (b.time as number));
    try { s.setMarkers(ms); } catch { /* time not in data */ }
  }, [loaded, JSON.stringify(lines), JSON.stringify(marks), line]);

  // live price into the current bar
  useEffect(() => {
    const s = series.current, l = last.current;
    if (!s || !l || live == null || state !== "ok") return;
    const now = Math.floor(Date.now() / 1000), step = STEP[interval];
    const bar: Candle = now >= l[0] + step
      ? [l[0] + Math.floor((now - l[0]) / step) * step, l[4], Math.max(l[4], live), Math.min(l[4], live), live, 0]
      : [l[0], l[1], Math.max(l[2], live), Math.min(l[3], live), live, l[5]];
    last.current = bar;
    try {
      if (line) (s as ISeriesApi<"Area">).update({ time: bar[0] as UTCTimestamp, value: bar[4] });
      else (s as ISeriesApi<"Candlestick">).update({ time: bar[0] as UTCTimestamp, open: bar[1], high: bar[2], low: bar[3], close: bar[4] });
    } catch { /* out-of-order tick after a reload */ }
  }, [live, state]);

  return (
    <div className={`chart-wrap ${compact ? "compact" : ""}`}>
      <div className="chart" ref={el}>
        {state !== "ok" && <div className="chart-msg">{state === "loading" ? "Loading chart…"
          : state === "empty" ? "No price history for this range" : "Chart unavailable"}</div>}
      </div>
      {!compact && <div className="grabber" />}
      <div className="ranges">
        <div className="ivl">
          <button className="ivl-btn" onClick={() => setMenu(m => !m)}>
            <Ic.candles size={18} className="up-ic" /> {interval} <Ic.updown size={14} className="muted" /></button>
          {menu && <div className="ivl-menu">{INTERVALS.map(i =>
            <button key={i} className={i === interval ? "on" : ""} onClick={() => { setInterval_(i); setMenu(false); }}>{i}</button>)}</div>}
        </div>
        <span className="sep" />
        {RANGES.map(([r, i]) => <button key={r} className={r === range ? "on" : ""}
          onClick={() => { setRange(r); setInterval_(i); }}>{r === "ALL" ? "All" : r}</button>)}
        <span className="sep" />
        <button className={`mode-btn ${line ? "on" : ""}`} onClick={() => setLine(l => !l)}
          aria-label={line ? "Show candles" : "Show line"}>{line ? <Ic.candles size={20} /> : <Ic.pulse size={20} />}</button>
      </div>
    </div>
  );
}
