import { useMemo, useState } from "react";
import type { AssetRow } from "../api";
import { compact, pct, price } from "../format";
import { AssetIcon, VenueIcon } from "./Icons";

export function MarketList({ markets, selected, onSelect }:
  { markets: AssetRow[]; selected: string; onSelect: (a: string) => void }) {
  const [q, setQ] = useState("");
  const [cat, setCat] = useState<"all" | "crypto" | "tradfi" | "multi">("all");
  const rows = useMemo(() => markets.filter(m =>
    (!q || m.asset.toLowerCase().includes(q.toLowerCase())) &&
    (cat === "all" || (cat === "multi" ? m.venues.length > 1 : m.category === cat))).slice(0, 250),
  [markets, q, cat]);
  return (
    <aside className="panel markets">
      <input className="search" placeholder={`Search ${markets.length} markets`} value={q} onChange={e => setQ(e.target.value)} />
      <div className="chips">
        {(["all", "crypto", "tradfi", "multi"] as const).map(c => (
          <button key={c} className={cat === c ? "chip on" : "chip"} onClick={() => setCat(c)}>
            {{ all: "All", crypto: "Crypto", tradfi: "Stocks & FX", multi: "Multi-venue" }[c]}</button>))}
      </div>
      <div className="mlist">
        {rows.map(m => (
          <button key={m.asset} className={`mrow ${m.asset === selected ? "on" : ""}`} onClick={() => onSelect(m.asset)}>
            <div className="mname"><AssetIcon asset={m.asset} size={22} /><b>{m.asset}</b>
              <span className="vstack" title={m.venues.map(v => v.venue).join(", ")}>
                {m.venues.map(v => <VenueIcon key={v.venue} venue={v.venue} size={14} />)}</span></div>
            <div className="mpx">{price(m.price)}
              <span className={(m.change_24h ?? 0) >= 0 ? "pos" : "neg"}>{pct(m.change_24h)}</span></div>
            <div className="mvol">{compact(m.volume_24h)}</div>
          </button>))}
        {!markets.length && <div className="empty">Loading markets…</div>}
      </div>
    </aside>
  );
}
