// Picks a backdrop for an asset logo so it never blends in: dark logos get a
// light disc, light/colourful logos a dark grey one. Logos come from our own
// /api/logo, so the canvas can read their pixels.
export const LOGO_DARK_BG = "#3b3934";
export const LOGO_LIGHT_BG = "#efe9dc";

const cache = new Map<string, string>();

export function logoBg(img: HTMLImageElement): string {
  const hit = cache.get(img.src);
  if (hit) return hit;
  let bg = LOGO_DARK_BG;
  try {
    const n = 24, c = document.createElement("canvas");
    c.width = c.height = n;
    const g = c.getContext("2d", { willReadFrequently: true })!;
    g.drawImage(img, 0, 0, n, n);
    const d = g.getImageData(0, 0, n, n).data;
    let sum = 0, cnt = 0;
    for (let i = 0; i < d.length; i += 4) {
      if (d[i + 3] < 128) continue;                      // ignore transparent pixels
      sum += (0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2]) / 255;
      cnt++;
    }
    if (cnt && sum / cnt < 0.42) bg = LOGO_LIGHT_BG;      // mostly dark logo
  } catch { /* unreadable: keep the dark default */ }
  cache.set(img.src, bg);
  return bg;
}
