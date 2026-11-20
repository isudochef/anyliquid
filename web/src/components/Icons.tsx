import { useState } from "react";
import { VENUE_COLORS } from "../format";

const VENUE_FILES: Record<string, string> = {
  hyperliquid: "/venues/hyperliquid.png", lighter: "/venues/lighter.svg",
  pacifica: "/venues/pacifica.png", aster: "/venues/aster.png",
};

/** Asset logo served by our API (resolved + cached server-side); letter badge if none. */
export function AssetIcon({ asset, size = 20 }: { asset: string; size?: number }) {
  const [failed, setFailed] = useState<string | null>(null);
  const style = { width: size, height: size, fontSize: Math.round(size * 0.42) };
  if (failed === asset) {
    return <span className="aicon letter" style={style} aria-hidden>{asset.replace(/^1000/, "").slice(0, 2)}</span>;
  }
  return <img className="aicon" style={style} src={`/api/logo/${encodeURIComponent(asset)}`} alt=""
    loading="lazy" decoding="async" onError={() => setFailed(asset)} />;
}

export function VenueIcon({ venue, size = 16, title }: { venue: string; size?: number; title?: string }) {
  const src = VENUE_FILES[venue];
  if (!src) return <i className="vdot" style={{ background: VENUE_COLORS[venue] ?? "var(--muted)" }} />;
  return <img className="vicon" src={src} alt="" title={title} width={size} height={size} />;
}
