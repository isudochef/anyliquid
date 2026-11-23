import { useState } from "react";
import { VENUE_COLORS } from "../format";

const VENUE_FILES: Record<string, string> = {
  hyperliquid: "/venues/hyperliquid.png", lighter: "/venues/lighter.svg",
  pacifica: "/venues/pacifica.png", aster: "/venues/aster.png",
};

/** Asset logo served by our API (resolved + cached server-side); letter badge if none. */
export function AssetIcon({ asset, size = 20 }: { asset: string; size?: number }) {
  const [failed, setFailed] = useState<string | null>(null);
  const style = { width: size, height: size, fontSize: Math.round(size * 0.36) };
  if (failed === asset) {
    return <span className="aicon letter" style={style} aria-hidden>{asset.replace(/^1000/, "").slice(0, 3)}</span>;
  }
  return <img className="aicon" style={style} src={`/api/logo/${encodeURIComponent(asset)}`} alt=""
    loading="lazy" decoding="async" onError={() => setFailed(asset)} />;
}

export function VenueIcon({ venue, size = 16, title }: { venue: string; size?: number; title?: string }) {
  const src = VENUE_FILES[venue];
  if (!src) return <i className="vdot" style={{ width: size, height: size, background: VENUE_COLORS[venue] ?? "var(--muted)" }} />;
  return <img className="vicon" src={src} alt="" title={title} width={size} height={size} />;
}

/** Asset logo with a badge for every exchange the asset can be traded on. */
export function AssetAvatar({ asset, venues, size = 52 }: { asset: string; venues: string[]; size?: number }) {
  const b = Math.max(14, Math.round(size * (venues.length > 3 ? 0.33 : 0.38)));
  return (
    <span className="avatar" style={{ width: size, height: size }}>
      <AssetIcon asset={asset} size={size} />
      {venues.length > 0 && (
        <span className="vbadges" title={venues.join(", ")}>
          {venues.map(v => <span key={v} className="vbadge" style={{ width: b, height: b }}>
            <VenueIcon venue={v} size={b} /></span>)}
        </span>)}
    </span>
  );
}

type P = { size?: number; className?: string };
const svg = (size = 24, className = "", d: React.ReactNode, fill = false) => (
  <svg className={className} width={size} height={size} viewBox="0 0 24 24" fill={fill ? "currentColor" : "none"}
    stroke={fill ? "none" : "currentColor"} strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" aria-hidden>{d}</svg>);

export const Ic = {
  home: ({ size, className }: P) => svg(size, className, <path d="M4 10.5 12 4l8 6.5V19a1.5 1.5 0 0 1-1.5 1.5H15v-6H9v6H5.5A1.5 1.5 0 0 1 4 19z" />, true),
  search: ({ size, className }: P) => svg(size, className, <><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></>),
  positions: ({ size, className }: P) => svg(size, className, <><path d="M4 19V5M4 19h16" /><path d="m7 14 4-4 3 3 5-6" /></>),
  wallet: ({ size, className }: P) => svg(size, className, <><rect x="3" y="6" width="18" height="14" rx="3" /><path d="M3 10h18M16 15h2" /></>),
  user: ({ size, className }: P) => svg(size, className, <><circle cx="12" cy="8" r="4" /><path d="M4 21c1.5-4 4.5-6 8-6s6.5 2 8 6" /></>),
  back: ({ size, className }: P) => svg(size, className, <path d="m15 5-7 7 7 7" />),
  star: ({ size, className }: P) => svg(size, className, <path d="m12 3.5 2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z" />),
  starFill: ({ size, className }: P) => svg(size, className, <path d="m12 3.5 2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z" />, true),
  share: ({ size, className }: P) => svg(size, className, <><path d="M12 15V3M7.5 7.5 12 3l4.5 4.5" /><path d="M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7" /></>),
  history: ({ size, className }: P) => svg(size, className, <><path d="M3.5 12a8.5 8.5 0 1 0 2.5-6L3.5 8.5" /><path d="M3.5 4v4.5H8M12 8v4.5l3 2" /></>),
  plus: ({ size, className }: P) => svg(size, className, <><circle cx="12" cy="12" r="9" /><path d="M12 8v8M8 12h8" /></>),
  close: ({ size, className }: P) => svg(size, className, <path d="M6 6l12 12M18 6 6 18" />),
  updown: ({ size, className }: P) => svg(size, className, <path d="m8 9 4-4 4 4M8 15l4 4 4-4" />),
  swap: ({ size, className }: P) => svg(size, className, <path d="M4 8h14l-3.5-3.5M20 16H6l3.5 3.5" />),
  pulse: ({ size, className }: P) => svg(size, className, <path d="M3 12h4l3-7 4 14 3-7h4" />),
  candles: ({ size, className }: P) => svg(size, className, <><path d="M6 4v16M12 7v10M18 5v12" /><rect x="4.5" y="8" width="3" height="7" rx=".5" fill="currentColor" /><rect x="10.5" y="10" width="3" height="4" rx=".5" fill="currentColor" /><rect x="16.5" y="7" width="3" height="6" rx=".5" fill="currentColor" /></>),
  chevrons: ({ size, className }: P) => svg(size, className, <path d="m6 7 5 5-5 5M13 7l5 5-5 5" />),
  backspace: ({ size, className }: P) => svg(size, className, <><path d="M9 5h11a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H9l-6-7z" fill="currentColor" stroke="none" /><path d="m11.5 9.5 5 5M16.5 9.5l-5 5" stroke="var(--bg)" strokeWidth="2.2" /></>),
  copy: ({ size, className }: P) => svg(size, className, <><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2" /></>),
  info: ({ size, className }: P) => svg(size, className, <><circle cx="12" cy="12" r="9" /><path d="M12 11v5M12 8h.01" /></>),
};

/** Our mark: two offset bars, up and down (long / short). */
export function Logo({ size = 34 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 34 34" aria-label="Perps">
      <rect x="5" y="9" width="10" height="20" rx="5" fill="#fff" />
      <rect x="19" y="5" width="10" height="20" rx="5" fill="var(--accent)" />
    </svg>
  );
}
