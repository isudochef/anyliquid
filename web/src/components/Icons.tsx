import { useState } from "react";
import { VENUE_COLORS } from "../format";
import { logoBg } from "../logoTone";

const VENUE_FILES: Record<string, string> = {
  hyperliquid: "/venues/hyperliquid.png", lighter: "/venues/lighter.svg",
  pacifica: "/venues/pacifica.png", aster: "/venues/aster.png", perpl: "/venues/perpl.svg",
  arcus: "/venues/arcus.png",
  risex: "/venues/risex.png",
  veranta: "/venues/veranta.png",
  katana: "/venues/katana.png",
};

/** Asset logo served by our API (resolved + cached server-side); letter badge if none. */
export function AssetIcon({ asset, size = 20 }: { asset: string; size?: number }) {
  const [failed, setFailed] = useState<string | null>(null);
  const style = { width: size, height: size, fontSize: Math.round(size * 0.36) };
  if (failed === asset) {
    return <span className="aicon letter" style={style} aria-hidden>{asset.replace(/^1000/, "").slice(0, 3)}</span>;
  }
  return <img className="aicon" style={style} src={`/api/logo/${encodeURIComponent(asset)}`} alt=""
    loading="lazy" decoding="async" onError={() => setFailed(asset)}
    onLoad={e => { const i = e.currentTarget; i.style.background = logoBg(i); }} />;
}

export function VenueIcon({ venue, size = 16, title }: { venue: string; size?: number; title?: string }) {
  const src = VENUE_FILES[venue];
  if (!src) return <i className="vdot" style={{ width: size, height: size, background: VENUE_COLORS[venue] ?? "var(--muted)" }} />;
  return <img className="vicon" src={src} alt="" title={title} width={size} height={size} />;
}

/** Asset logo with a badge for every exchange the asset can be traded on. */
export function AssetAvatar({ asset, venues, size = 52 }: { asset: string; venues: string[]; size?: number }) {
  // At most 3 logos; the rest collapse into a "+N" badge so the row never
  // grows past the avatar.
  const MAX = 3;
  const shown = venues.length > MAX ? venues.slice(0, MAX - 1) : venues;
  const more = venues.length - shown.length;
  const b = Math.max(14, Math.round(size * (venues.length > 2 ? 0.33 : 0.38)));
  return (
    <span className="avatar" style={{ width: size, height: size }}>
      <AssetIcon asset={asset} size={size} />
      {venues.length > 0 && (
        <span className="vbadges" title={venues.join(", ")}>
          {more > 0 && <span className="vbadge more" style={{ minWidth: b, height: b, borderRadius: b / 2, fontSize: Math.max(9, Math.round(b * 0.55)) }}>
            {more}+</span>}
          {[...shown].reverse().map(v => <span key={v} className="vbadge" style={{ width: b, height: b }}>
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
  plusBare: ({ size, className }: P) => svg(size, className, <path d="M12 5v14M5 12h14" />),
  check: ({ size, className }: P) => svg(size, className, <path d="m5 12.5 4.5 4.5L19 7.5" />),
  gear: ({ size, className }: P) => svg(size, className, <path fillRule="evenodd" d="M10.3 2.5h3.4l.5 2.6c.6.2 1.1.5 1.6.9l2.5-.9 1.7 3-2 1.7c.1.6.1 1.2 0 1.8l2 1.7-1.7 3-2.5-.9c-.5.4-1 .7-1.6.9l-.5 2.6h-3.4l-.5-2.6c-.6-.2-1.1-.5-1.6-.9l-2.5.9-1.7-3 2-1.7a5 5 0 0 1 0-1.8l-2-1.7 1.7-3 2.5.9c.5-.4 1-.7 1.6-.9zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z" />, true),
  edit: ({ size, className }: P) => svg(size, className, <path d="M4 20h4L18.5 9.5a2.8 2.8 0 0 0-4-4L4 16v4zM13.5 6.5l4 4" />),
  dots: ({ size, className }: P) => svg(size, className, <><circle cx="5.5" cy="12" r="1.8" /><circle cx="12" cy="12" r="1.8" /><circle cx="18.5" cy="12" r="1.8" /></>, true),
  dollar: ({ size, className }: P) => svg(size, className, <path d="M12 3v18M16.5 7.5c-.6-1.3-2.2-2.2-4.5-2.2-2.6 0-4.3 1.3-4.3 3.2 0 4.6 9 2.4 9 7 0 2-1.9 3.3-4.7 3.3-2.4 0-4.2-1-4.8-2.6" />),
  qr: ({ size, className }: P) => svg(size, className, <><rect x="3.5" y="3.5" width="6.5" height="6.5" rx="1.2" /><rect x="14" y="3.5" width="6.5" height="6.5" rx="1.2" /><rect x="3.5" y="14" width="6.5" height="6.5" rx="1.2" /><path d="M14 14h2.5v2.5H14zM18 18h2.5v2.5H18zM14 20.5h2M20.5 14v2" /></>),
  card: ({ size, className }: P) => svg(size, className, <path fillRule="evenodd" d="M2.5 7.5A2.5 2.5 0 0 1 5 5h14a2.5 2.5 0 0 1 2.5 2.5V9h-19zm0 4h19v5a2.5 2.5 0 0 1-2.5 2.5H5a2.5 2.5 0 0 1-2.5-2.5zm3 3.5v1.5h4V15z" />, true),
  flask: ({ size, className }: P) => svg(size, className, <><path d="M9.5 3h5M10 3v6.2L4.8 18.3A1.8 1.8 0 0 0 6.4 21h11.2a1.8 1.8 0 0 0 1.6-2.7L14 9.2V3" /><path d="M7.5 15h9" /></>),
  arrowOut: ({ size, className }: P) => svg(size, className, <><path d="M12 15V4M7.5 8.5 12 4l4.5 4.5" /><path d="M5 14v4.5A1.5 1.5 0 0 0 6.5 20h11a1.5 1.5 0 0 0 1.5-1.5V14" /></>),
  layers: ({ size, className }: P) => svg(size, className, <><path d="m12 3 9 5-9 5-9-5z" /><path d="m3 13 9 5 9-5" /></>),
  key: ({ size, className }: P) => svg(size, className, <><circle cx="8" cy="15" r="4.5" /><path d="m11.2 11.8 8.3-8.3M16.5 6.5l2.5 2.5M14.5 8.5l2 2" /></>),
  logout: ({ size, className }: P) => svg(size, className, <><path d="M14 4h4.5A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5H14" /><path d="M10 16.5 5.5 12 10 7.5M5.5 12H15" /></>),
  target: ({ size, className }: P) => svg(size, className, <><circle cx="12" cy="12" r="8" /><circle cx="12" cy="12" r="3.5" /><path d="M12 1.5v4M12 18.5v4M1.5 12h4M18.5 12h4" /></>),
  mail: ({ size, className }: P) => svg(size, className, <><rect x="3" y="5.5" width="18" height="13" rx="2.5" /><path d="m3.5 7 8.5 6 8.5-6" /></>),
};

/** Our mark: three exchange lines merging into one route (a yellow stop). */
export function Logo({ size = 34 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" aria-label="Anyliquid">
      <rect width="64" height="64" rx="16" fill="#121212" />
      <g transform="translate(7 6.4) scale(.8)">
        <path d="M8 16c16 0 20 16 32 16M8 32h32M8 48c16 0 20-16 32-16" stroke="#efe9dc" strokeWidth="6" fill="none" strokeLinecap="round" />
        <circle cx="47" cy="32" r="8" fill="#ffc72c" stroke="#efe9dc" strokeWidth="3" />
      </g>
    </svg>
  );
}
