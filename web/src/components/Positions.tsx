import type { Position } from "../api";
import { price, signedUsd, usd } from "../format";
import { AssetIcon, VenueIcon } from "./Icons";

export function Positions({ positions, onClose, onSelect }:
  { positions: Position[]; onClose: (p: Position) => void; onSelect: (a: string) => void }) {
  if (!positions.length) return <div className="empty">No open positions. Pick a market and go long or short; we'll find the venue.</div>;
  return (
    <div className="table-wrap">
      <table className="positions">
        <thead><tr><th>Market</th><th>Size</th><th>Entry</th><th>Mark</th><th>Liq.</th><th>PnL</th><th>Venue</th><th /></tr></thead>
        <tbody>{positions.map(p => {
          const roe = p.margin ? (p.upnl / p.margin) * 100 : null;
          return (
            <tr key={p.venue + p.asset}>
              <td><button className="link strong asset-link" onClick={() => onSelect(p.asset)}><AssetIcon asset={p.asset} size={18} />{p.asset}</button>
                <span className={`side ${p.side}`}>{p.side === "long" ? "Long" : "Short"} {p.leverage ? `${Math.round(p.leverage)}x` : ""}</span></td>
              <td>{usd(p.notional)}</td>
              <td>{price(p.entry)}</td>
              <td>{price(p.mark)}</td>
              <td className="muted">{price(p.liq_price)}</td>
              <td className={p.upnl >= 0 ? "pos" : "neg"}>{signedUsd(p.upnl, 3)}{roe != null && <span className="small"> ({roe.toFixed(1)}%)</span>}</td>
              <td><span className="venue-chip"><VenueIcon venue={p.venue} size={14} />{p.venue}</span></td>
              <td><button className="btn small" onClick={() => onClose(p)}>Close</button></td>
            </tr>);
        })}</tbody>
      </table>
    </div>
  );
}
