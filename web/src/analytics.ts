// Analytics for the app and the landing page, through Google Tag Manager.
//
// GTM loads; which tags fire (Google Analytics 4 etc.) is configured in the
// GTM container itself. Everything here goes into window.dataLayer:
//   page_view  {page_path, page_location, page_title}  one per app screen (the
//              app routes by #hash, which isn't a page load) and per landing load
//   <event>    {asset, venue, side, leverage, ...}     product events (track)
// Off on localhost and the paper-mode build, so testing doesn't count. Nothing
// personal is sent: no email, wallet address, sizes or amounts.

export const GTM_ID = "GTM-5XD7WSX4";

declare global {
  interface Window { dataLayer: Record<string, unknown>[] }
}

let on = false;

export function initAnalytics({ paper = false } = {}): void {
  const local = ["localhost", "127.0.0.1"].includes(location.hostname);
  if (on || !GTM_ID || local || paper) return;
  on = true;
  window.dataLayer = window.dataLayer || [];
  window.dataLayer.push({ "gtm.start": Date.now(), event: "gtm.js" });
  const s = document.createElement("script");
  s.async = true;
  s.src = `https://www.googletagmanager.com/gtm.js?id=${GTM_ID}`;
  document.head.appendChild(s);
}

/** One screen, e.g. "/asset/BTC" (the app's hash route on app.anyliquid.xyz) or
 *  "/" (the marketing page on www.anyliquid.xyz); page_location tells them apart. */
export function pageView(path: string, title?: string): void {
  if (!on) return;
  window.dataLayer.push({ event: "page_view", page_path: path,
    page_location: `${location.origin}${path}`, page_title: title ?? document.title });
}

type Params = Record<string, string | number | boolean | null | undefined>;

/** A product event, e.g. track("trade_opened", { asset: "BTC", venue: "aster" }). */
export function track(name: string, params: Params = {}): void {
  if (!on) return;
  window.dataLayer.push({ event: name, ...params });
}
