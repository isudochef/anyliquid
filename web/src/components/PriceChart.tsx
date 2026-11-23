import { useEffect, useRef, useState } from "react";
import { ColorType, CrosshairMode, LineStyle, createChart,
  type IChartApi, type ISeriesApi, type UTCTimestamp } from "lightweight-charts";
import { api } from "../api";
import { price } from "../format";
import { Ic } from "./Icons";

type Candle = [number, number, number, number, number, number];   // t, o, h, l, c, v
const INTERVALS = ["1m", "5m", "15m", "1h", "4h", "1d", "1w"] as const;
const RANGES = [["1D", "15m"], ["1W", "1h"], ["3M", "4h"], ["6M", "1d"], ["1Y", "1d"], ["ALL", "1w"]] as const;
const STEP: Record<string, number> = { "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800 };

const css = (v: string) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

/** Candles (or a line) for one asset, with the live price folded into the last bar. */
export function PriceChart({ asset, live }: { asset: string; live: number | null }) {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | ISeriesApi<"Area"> | null>(null);
  const last = useRef<Candle | null>(null);
  const [range, setRange] = useState<string>("1D");
  const [interval, setInterval_] = useState<string>("15m");
  const [line, setLine] = useState(false);
  const [menu, setMenu] = useState(false);
  const [state, setState] = useState<"loading" | "ok" | "empty" | "error">("loading");

  // chart + series
  useEffect(() => {
    if (!el.current) return;
    const up = css("--up"), down = css("--down"), muted = css("--muted");
    const c = createChart(el.current, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: muted,
        fontFamily: "Inter, system-ui, sans-serif", fontSize: 12, attributionLogo: false } as any,
      grid: { vertLines: { visible: false }, horzLines: { visible: false } },
      rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.12, bottom: 0.08 } },
      timeScale: { borderVisible: false, visible: false, rightOffset: 6 },
      crosshair: { mode: CrosshairMode.Magnet,
        vertLine: { color: "#ffffff33", labelBackgroundColor: "#22222c" },
        horzLine: { color: "#ffffff33", labelBackgroundColor: "#22222c" } },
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

  // history
  useEffect(() => {
    let stop = false;
    const load = async (first: boolean) => {
      if (first) setState("loading");
      try {
        const d = await api<{ candles: Candle[] }>(`/candles/${encodeURIComponent(asset)}?interval=${interval}&range=${range}`);
        if (stop || !series.current) return;
        const cs = d.candles;
        last.current = cs.at(-1) ?? null;
        if (line) (series.current as ISeriesApi<"Area">).setData(cs.map(c => ({ time: c[0] as UTCTimestamp, value: c[4] })));
        else (series.current as ISeriesApi<"Candlestick">).setData(cs.map(c =>
          ({ time: c[0] as UTCTimestamp, open: c[1], high: c[2], low: c[3], close: c[4] })));
        if (first) chart.current?.timeScale().fitContent();
        setState(cs.length ? "ok" : "empty");
      } catch { if (!stop && first) setState("error"); }
    };
    load(true);
    const t = setInterval(() => load(false), 30000);
    return () => { stop = true; clearInterval(t); };
  }, [asset, interval, range, line]);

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
    <div className="chart-wrap">
      <div className="chart" ref={el}>
        {state !== "ok" && <div className="chart-msg">{state === "loading" ? "Loading chart…"
          : state === "empty" ? "No price history for this range" : "Chart unavailable"}</div>}
      </div>
      <div className="grabber" />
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
