import type { BookView, CoverTheme } from "@/lib/books";

const THEME_PALETTES: Record<
  CoverTheme,
  { bg1: string; bg2: string; accent: string; badge: string }
> = {
  sunshine: {
    bg1: "#FFE082",
    bg2: "#DCF4F0",
    accent: "#EF6D4F",
    badge: "#FFFDF8",
  },
  sky: {
    bg1: "#BFE8FF",
    bg2: "#FFF2C6",
    accent: "#173F47",
    badge: "#FFFDF8",
  },
  meadow: {
    bg1: "#C3EAC6",
    bg2: "#FFF3C4",
    accent: "#1F6E58",
    badge: "#FFFDF8",
  },
  berry: {
    bg1: "#F5C8E0",
    bg2: "#FFF1BD",
    accent: "#EF6D4F",
    badge: "#FFFDF8",
  },
};

function escapeXml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function wrapSvgTitle(title: string, maxChars: number): string[] {
  const words = title.trim().split(/\s+/);
  const lines: string[] = [];
  let current = "";
  for (const word of words) {
    const next = current ? `${current} ${word}` : word;
    if (next.length > maxChars && current) {
      lines.push(current);
      current = word;
    } else {
      current = next;
    }
  }
  if (current) lines.push(current);
  return lines.slice(0, 4);
}

export function generateSvgBookCover(
  book: Pick<
    BookView,
    "title" | "subtitle" | "author" | "ageLabel" | "coverTheme" | "palette"
  >,
  variant: "cover" | "hero" = "cover",
): string {
  const width = variant === "hero" ? 1200 : 900;
  const height = 900;
  const theme = THEME_PALETTES[book.coverTheme ?? "sunshine"];
  const bg1 = book.palette?.[1]?.hex || theme.bg1;
  const bg2 = book.palette?.[3]?.hex || theme.bg2;
  const ink = "#173F47";

  const lines = wrapSvgTitle(book.title, variant === "hero" ? 22 : 16);
  const startY = 390 - (lines.length - 1) * 38;

  const titleTspans = lines
    .map(
      (line, idx) =>
        `<tspan x="${width / 2}" dy="${idx === 0 ? 0 : 78}">${escapeXml(line)}</tspan>`,
    )
    .join("");

  return `<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="${escapeXml(bg1)}" />
      <stop offset="100%" stop-color="${escapeXml(bg2)}" />
    </linearGradient>
  </defs>
  <rect width="${width}" height="${height}" fill="url(#bg)" />
  <circle cx="${width - 110}" cy="120" r="170" fill="#FFFFFF" fill-opacity="0.28" />
  <circle cx="120" cy="${height - 110}" r="190" fill="#FFFFFF" fill-opacity="0.25" />
  <rect x="54" y="54" width="${width - 108}" height="${height - 108}" rx="42" fill="#FFFDF8" fill-opacity="0.52" stroke="#FFFFFF" stroke-opacity="0.8" stroke-width="4" />
  <rect x="${width / 2 - 145}" y="116" width="290" height="46" rx="23" fill="#FFFDF8" />
  <text x="${width / 2}" y="146" text-anchor="middle" font-family="Nunito, system-ui, sans-serif" font-size="18" font-weight="900" letter-spacing="3" fill="#EF6D4F">GIGGLE &amp; SNOOZE</text>
  <text x="${width / 2}" y="${startY}" text-anchor="middle" font-family="Georgia, serif" font-size="66" font-weight="900" fill="${ink}">
    ${titleTspans}
  </text>
  ${
    book.subtitle
      ? `<text x="${width / 2}" y="${startY + lines.length * 78 + 16}" text-anchor="middle" font-family="Nunito, system-ui, sans-serif" font-size="28" font-weight="800" fill="#EF6D4F">${escapeXml(book.subtitle)}</text>`
      : ""
  }
  <text x="${width / 2}" y="${height - 115}" text-anchor="middle" font-family="Nunito, system-ui, sans-serif" font-size="24" font-weight="800" fill="${ink}" fill-opacity="0.78">by ${escapeXml(book.author)} • ${escapeXml(book.ageLabel)}</text>
</svg>`;
}
