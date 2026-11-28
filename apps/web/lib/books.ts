export type AgeGroup = "0-3" | "3-5" | "6-8" | "9-12";
export type AccessLevel = "free" | "paid";
export type BookFormat = "epub" | "pdf" | "both";
export type CoverTheme = "sky" | "berry" | "meadow" | "sunshine";
export type BookSource = "s3" | "local" | "catalog";

export const YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@GiggleSnooze/videos";
export const YOUTUBE_CHANNEL_HANDLE = "@GiggleSnooze";

export type MediaAsset = {
  url: string;
  alt?: string;
  width?: number;
  height?: number;
};

export type PaletteSwatch = {
  name: string;
  hex: string;
};

export type StoryPageView = {
  page: number;
  title?: string;
  text: string;
  illustrationUrl?: string | null;
};

export type BookView = {
  id: string;
  title: string;
  subtitle?: string | null;
  slug: string;
  author: string;
  summary: string;
  dedication?: string | null;
  ageGroup: AgeGroup;
  ageLabel: string;
  ageMin: number;
  ageMax: number;
  pageCount: number;
  readMinutes: number;
  accessLevel: AccessLevel;
  format: BookFormat;
  coverTheme: CoverTheme;
  palette?: PaletteSwatch[];
  pdfUrl: string;
  hasBuiltPdf: boolean;
  youtubeUrl: string;
  youtubeVideoId?: string | null;
  youtubeChannelUrl: string;
  cover?: MediaAsset | null;
  heroImage?: MediaAsset | null;
  sampleImage?: MediaAsset | null;
  storyPreviewPages?: StoryPageView[];
  source: BookSource;
};

export type BooksCatalogResponse = {
  books: BookView[];
  total: number;
  source: BookSource;
  youtubeChannelUrl: string;
};

export const AGE_FILTERS = [
  "All ages",
  "0–3",
  "3–5",
  "6–8",
  "9–12",
] as const;

export type AgeFilter = (typeof AGE_FILTERS)[number];

const SLUG_REGEX = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

export function isValidBookSlug(slug: string): boolean {
  return SLUG_REGEX.test(slug);
}

export function isUnoptimizedImageUrl(url?: string | null): boolean {
  if (!url) return false;
  return (
    url.startsWith("/api/") ||
    url.includes("X-Amz-Signature") ||
    url.includes("x-amz-signature")
  );
}

export function extractYouTubeVideoId(url?: string | null): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    const host = parsed.hostname.replace(/^www\./i, "").toLowerCase();
    if (host === "youtu.be") {
      const id = parsed.pathname.split("/").filter(Boolean)[0];
      return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
    }
    if (host === "youtube.com" || host === "m.youtube.com") {
      const v = parsed.searchParams.get("v");
      if (v && /^[A-Za-z0-9_-]{11}$/.test(v)) return v;
      const parts = parsed.pathname.split("/").filter(Boolean);
      if (
        (parts[0] === "embed" || parts[0] === "shorts") &&
        parts[1] &&
        /^[A-Za-z0-9_-]{11}$/.test(parts[1])
      ) {
        return parts[1];
      }
    }
  } catch {
    return null;
  }
  return null;
}

export function parseAgeRange(raw?: string | null): {
  ageGroup: AgeGroup;
  ageLabel: string;
  ageMin: number;
  ageMax: number;
} {
  if (!raw || !raw.trim()) {
    return {
      ageGroup: "3-5",
      ageLabel: "Ages 3–6",
      ageMin: 3,
      ageMax: 6,
    };
  }

  const numbers = Array.from(raw.matchAll(/\d+/g), (m) => Number(m[0]));
  if (numbers.length >= 2) {
    const ageMin = Math.min(numbers[0], numbers[1]);
    const ageMax = Math.max(numbers[0], numbers[1]);
    const midpoint = (ageMin + ageMax) / 2;
    let ageGroup: AgeGroup = "3-5";
    if (midpoint <= 2.5) ageGroup = "0-3";
    else if (midpoint <= 5.5) ageGroup = "3-5";
    else if (midpoint <= 8.5) ageGroup = "6-8";
    else ageGroup = "9-12";

    return {
      ageGroup,
      ageLabel: `Ages ${ageMin}–${ageMax}`,
      ageMin,
      ageMax,
    };
  }

  if (numbers.length === 1) {
    const n = numbers[0];
    const ageGroup: AgeGroup =
      n <= 3 ? "0-3" : n <= 5 ? "3-5" : n <= 8 ? "6-8" : "9-12";
    return {
      ageGroup,
      ageLabel: `Ages ${n}+`,
      ageMin: n,
      ageMax: Math.max(n + 2, 12),
    };
  }

  return {
    ageGroup: "3-5",
    ageLabel: raw.trim(),
    ageMin: 3,
    ageMax: 6,
  };
}

const FILTER_BOUNDS: Record<Exclude<AgeFilter, "All ages">, [number, number]> = {
  "0–3": [0, 3],
  "3–5": [3, 5],
  "6–8": [6, 8],
  "9–12": [9, 12],
};

export function matchesAgeFilter(
  book: Pick<BookView, "ageGroup" | "ageMin" | "ageMax">,
  filter: AgeFilter,
): boolean {
  if (filter === "All ages") return true;
  const normalized = filter.replace("–", "-");
  if (book.ageGroup === normalized) return true;
  const bounds = FILTER_BOUNDS[filter];
  if (!bounds) return true;
  const [min, max] = bounds;
  return book.ageMin <= max && book.ageMax >= min;
}

export function formatAgeLabel(
  ageOrBook: AgeGroup | Pick<BookView, "ageGroup" | "ageLabel">,
): string {
  if (typeof ageOrBook === "string") {
    return `Ages ${ageOrBook.replace("-", "–")}`;
  }
  return ageOrBook.ageLabel || `Ages ${ageOrBook.ageGroup.replace("-", "–")}`;
}

export function formatEditionLabel(_format: BookFormat): string {
  return "Storybook";
}

export function pickCoverTheme(slug: string): CoverTheme {
  const themes: CoverTheme[] = ["sunshine", "sky", "meadow", "berry"];
  let hash = 0;
  for (let i = 0; i < slug.length; i++) {
    hash = (hash * 31 + slug.charCodeAt(i)) >>> 0;
  }
  return themes[hash % themes.length];
}
