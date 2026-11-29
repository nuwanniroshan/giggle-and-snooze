import { createReadStream } from "node:fs";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { Readable } from "node:stream";

import {
  type AccessLevel,
  type BookFormat,
  type BookSource,
  type BookView,
  extractYouTubeVideoId,
  isValidBookSlug,
  type PaletteSwatch,
  parseAgeRange,
  pickCoverTheme,
  type StoryPageView,
  YOUTUBE_CHANNEL_URL,
} from "@/lib/books";
import { generateStorybookPdf } from "@/lib/server/fallback-pdf";
import {
  getPublicOrPresignedS3Url,
  getS3Config,
  getS3Json,
  listS3Objects,
  type S3Config,
  s3Fetch,
} from "@/lib/server/s3";
import { generateSvgBookCover } from "@/lib/server/svg-cover";

type RawBookJson = {
  metadata?: {
    title?: string;
    subtitle?: string;
    author?: string;
    age_range?: string;
    digital_page_count?: number;
    blurb?: string;
    dedication?: string;
    access?: string;
    youtube_url?: string;
    youtubeUrl?: string;
  };
  access?: string;
  youtube_url?: string;
  youtubeUrl?: string;
  pages?: Array<{
    page_number?: number;
    title?: string;
    text?: string;
    illustration_file?: string;
  }>;
};

type RawBlueprintJson = {
  art?: {
    palette?: Array<{ name?: string; hex?: string }>;
  };
};

type RawUploadsJson = {
  uploads?: Array<{
    video_id?: string;
    url?: string;
    state?: string;
    privacy?: string;
  }>;
};

const MIME_BY_EXT: Record<string, string> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".svg": "image/svg+xml",
  ".pdf": "application/pdf",
};

function fileStem(title: string): string {
  return title.replace(/[^A-Za-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
}

function humanizeSlug(slug: string): string {
  return slug
    .split("-")
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

function estimateReadMinutes(pageCount: number, pages?: RawBookJson["pages"]): number {
  if (pages && pages.length > 0) {
    const words = pages.reduce(
      (sum, p) => sum + (p.text ? p.text.trim().split(/\s+/).length : 0),
      0,
    );
    if (words > 0) {
      return Math.max(3, Math.round(words / 110));
    }
  }
  return Math.max(3, Math.round(pageCount * 0.5));
}

function resolveYoutubeLink(
  rawBook: RawBookJson | null,
  uploads: RawUploadsJson | null,
): { youtubeUrl: string; youtubeVideoId: string | null } {
  const explicit =
    rawBook?.metadata?.youtube_url ||
    rawBook?.metadata?.youtubeUrl ||
    rawBook?.youtube_url ||
    rawBook?.youtubeUrl;

  if (explicit && explicit.trim()) {
    const trimmed = explicit.trim();
    return {
      youtubeUrl: trimmed,
      youtubeVideoId: extractYouTubeVideoId(trimmed),
    };
  }

  const validUploads = (uploads?.uploads || []).filter(
    (u) => u && u.state !== "not_found" && (u.url || u.video_id),
  );
  if (validUploads.length > 0) {
    const latest = validUploads[validUploads.length - 1];
    const videoId = latest.video_id || extractYouTubeVideoId(latest.url) || null;
    const url =
      latest.url ||
      (videoId
        ? `https://www.youtube.com/watch?v=${videoId}`
        : YOUTUBE_CHANNEL_URL);
    return { youtubeUrl: url, youtubeVideoId: videoId };
  }

  return { youtubeUrl: YOUTUBE_CHANNEL_URL, youtubeVideoId: null };
}

function extractPalette(blueprint: RawBlueprintJson | null): PaletteSwatch[] | undefined {
  const raw = blueprint?.art?.palette;
  if (!Array.isArray(raw)) return undefined;
  const swatches = raw
    .filter(
      (item): item is { name: string; hex: string } =>
        Boolean(
          item &&
            typeof item.name === "string" &&
            typeof item.hex === "string" &&
            /^#[0-9a-fA-F]{6}$/.test(item.hex.trim()),
        ),
    )
    .map((item) => ({ name: item.name.trim(), hex: item.hex.trim() }));
  return swatches.length > 0 ? swatches : undefined;
}

async function fileExists(target: string): Promise<boolean> {
  try {
    const stat = await fs.stat(target);
    return stat.isFile();
  } catch {
    return false;
  }
}

async function dirExists(target: string): Promise<boolean> {
  try {
    const stat = await fs.stat(target);
    return stat.isDirectory();
  } catch {
    return false;
  }
}

async function readJsonFile<T>(filePath: string): Promise<T | null> {
  try {
    const content = await fs.readFile(filePath, "utf-8");
    return JSON.parse(content) as T;
  } catch {
    return null;
  }
}

async function readDotenvValue(
  keys: string[],
  files: string[],
): Promise<string | null> {
  for (const filePath of files) {
    try {
      const text = await fs.readFile(filePath, "utf-8");
      for (const rawLine of text.split(/\r?\n/)) {
        const trimmed = rawLine.trim();
        if (!trimmed || trimmed.startsWith("#")) continue;
        const line = trimmed.startsWith("export ")
          ? trimmed.slice(7).trim()
          : trimmed;
        const eqIdx = line.indexOf("=");
        if (eqIdx <= 0) continue;
        const key = line.slice(0, eqIdx).trim();
        if (!keys.includes(key)) continue;
        let val = line.slice(eqIdx + 1).trim();
        if (
          val.length >= 2 &&
          (val[0] === '"' || val[0] === "'") &&
          val[0] === val[val.length - 1]
        ) {
          val = val.slice(1, -1).trim();
        }
        if (val) return val;
      }
    } catch {
      // Ignore missing or unreadable env file
    }
  }
  return null;
}

async function resolveMonorepoRoot(): Promise<string> {
  const cwd = process.cwd();
  if (await fileExists(path.join(cwd, "pnpm-workspace.yaml"))) {
    return cwd;
  }
  const twoUp = path.resolve(cwd, "..", "..");
  if (await fileExists(path.join(twoUp, "pnpm-workspace.yaml"))) {
    return twoUp;
  }
  return cwd;
}

async function normalizeBooksDir(
  candidateInput: string,
  baseDir: string,
): Promise<string> {
  const expanded = candidateInput.startsWith("~")
    ? path.join(os.homedir(), candidateInput.slice(1))
    : candidateInput;
  const resolved = path.isAbsolute(expanded)
    ? expanded
    : path.resolve(baseDir, expanded);
  const nested = path.join(resolved, "books");
  if ((await dirExists(nested)) && !(await fileExists(path.join(nested, "book.json")))) {
    return nested;
  }
  return resolved;
}

export async function resolveLocalBooksDir(): Promise<string | null> {
  const monorepoRoot = await resolveMonorepoRoot();

  // 1. Explicit environment variables
  const explicitEnv =
    process.env.BOOKS_LOCAL_DIR?.trim() || process.env.KIDDO_BOOKS_DIR?.trim();
  if (explicitEnv) {
    const dir = await normalizeBooksDir(explicitEnv, monorepoRoot);
    if (await dirExists(dir)) return dir;
  }

  // 2. Monorepo or studio dotenv files
  const studioRoot = path.join(monorepoRoot, "apps", "studio");
  const dotenvVal = await readDotenvValue(
    ["BOOKS_LOCAL_DIR", "KIDDO_BOOKS_DIR"],
    [
      path.join(monorepoRoot, ".env.local"),
      path.join(monorepoRoot, ".env"),
      path.join(studioRoot, ".env.local"),
      path.join(studioRoot, ".env"),
    ],
  );
  if (dotenvVal) {
    const dir = await normalizeBooksDir(dotenvVal, monorepoRoot);
    if (await dirExists(dir)) return dir;
  }

  // 3. ~/.config/kiddo/settings.json (same config Studio /settings uses)
  try {
    const configDir =
      process.env.KIDDO_CONFIG_DIR?.trim() ||
      path.join(os.homedir(), ".config", "kiddo");
    const settings = await readJsonFile<{ books_dir?: string }>(
      path.join(configDir, "settings.json"),
    );
    if (settings?.books_dir?.trim()) {
      const dir = await normalizeBooksDir(settings.books_dir.trim(), monorepoRoot);
      if (await dirExists(dir)) return dir;
    }
  } catch {
    // Ignore permission errors in restricted sandboxes
  }

  // 4. Default sibling library: <monorepo>-library/books
  const siblingLibrary = path.join(
    path.dirname(monorepoRoot),
    `${path.basename(monorepoRoot)}-library`,
    "books",
  );
  if (await dirExists(siblingLibrary)) {
    return siblingLibrary;
  }

  // 5. Repo-local books/ folder
  const repoBooks = path.join(monorepoRoot, "books");
  if (await dirExists(repoBooks)) {
    return repoBooks;
  }

  return null;
}

function rankPdfName(filename: string, stem?: string): number {
  const lower = filename.toLowerCase();
  if (!lower.endsWith(".pdf")) return -1;
  if (lower.includes("wrap_cover")) return 1;
  if (stem && filename === `${stem}_Complete_Reader.pdf`) return 100;
  if (lower.endsWith("_complete_reader.pdf")) return 95;
  if (lower.includes("digital_edition")) return 90;
  if (lower === "reader.pdf" || lower === "book.pdf") return 85;
  if (lower.includes("print_interior")) return 40;
  return 70;
}

async function findBestLocalPdf(
  bookDir: string,
  title?: string,
): Promise<string | null> {
  const stem = title ? fileStem(title) : undefined;
  const candidates: Array<{ filePath: string; score: number }> = [];

  for (const sub of ["build", ""]) {
    const dir = sub ? path.join(bookDir, sub) : bookDir;
    try {
      const entries = await fs.readdir(dir, { withFileTypes: true });
      for (const entry of entries) {
        if (!entry.isFile()) continue;
        const score = rankPdfName(entry.name, stem);
        if (score > 0) {
          candidates.push({ filePath: path.join(dir, entry.name), score });
        }
      }
    } catch {
      // Ignore missing subdirectory
    }
  }

  candidates.sort((a, b) => b.score - a.score);
  return candidates[0]?.filePath ?? null;
}

async function findLocalCoverPath(
  bookDir: string,
  kind: "cover" | "hero",
  title?: string,
): Promise<string | null> {
  const stem = title ? fileStem(title) : undefined;
  const relativeCandidates =
    kind === "hero"
      ? [
          "illustrations/cover_front.png",
          "illustrations/page_01.png",
          ...(stem ? [`build/${stem}_Front_Cover.png`] : []),
          "illustrations/cover_front_print.png",
          "cover.jpg",
          "cover.png",
        ]
      : [
          ...(stem ? [`build/${stem}_Front_Cover.png`] : []),
          "illustrations/cover_front_print.png",
          "illustrations/cover_front.png",
          "cover.jpg",
          "cover.png",
          "illustrations/page_01.png",
        ];

  for (const rel of relativeCandidates) {
    const full = path.join(bookDir, rel);
    if (await fileExists(full)) return full;
  }

  // Check any *_Front_Cover.* in build/
  try {
    const buildFiles = await fs.readdir(path.join(bookDir, "build"));
    const frontCover = buildFiles.find((name) =>
      /_front_cover\.(png|jpe?g|webp)$/i.test(name),
    );
    if (frontCover) return path.join(bookDir, "build", frontCover);
  } catch {
    // Ignore
  }

  // Fallback to any illustration or nook image inside the book folder
  for (const sub of ["illustrations", "nooks"]) {
    try {
      const files = (await fs.readdir(path.join(bookDir, sub)))
        .filter((name) => /\.(png|jpe?g|webp)$/i.test(name))
        .sort();
      const preferred =
        files.find((f) => f.toLowerCase().startsWith("cover")) ||
        files.find((f) => f.toLowerCase().startsWith("page_01")) ||
        files[0];
      if (preferred) return path.join(bookDir, sub, preferred);
    } catch {
      // Ignore
    }
  }

  return null;
}

async function loadLocalBookBySlug(
  booksDir: string,
  slug: string,
): Promise<BookView | null> {
  if (!isValidBookSlug(slug)) return null;
  const bookDir = path.join(booksDir, slug);
  if (!(await dirExists(bookDir))) return null;

  const rawBook = await readJsonFile<RawBookJson>(path.join(bookDir, "book.json"));
  const pdfPath = await findBestLocalPdf(bookDir, rawBook?.metadata?.title);
  if (!rawBook && !pdfPath) return null;

  const [blueprint, uploads] = await Promise.all([
    readJsonFile<RawBlueprintJson>(path.join(bookDir, "blueprint.json")),
    readJsonFile<RawUploadsJson>(path.join(bookDir, "youtube", "uploads.json")),
  ]);

  const title = rawBook?.metadata?.title?.trim() || humanizeSlug(slug);
  const subtitle = rawBook?.metadata?.subtitle?.trim() || null;
  const author = rawBook?.metadata?.author?.trim() || "Giggle & Snooze";
  const summary =
    rawBook?.metadata?.blurb?.trim() ||
    rawBook?.pages?.[0]?.text?.trim() ||
    `Read ${title}, an illustrated Giggle & Snooze storybook.`;
  const dedication = rawBook?.metadata?.dedication?.trim() || null;

  const { ageGroup, ageLabel, ageMin, ageMax } = parseAgeRange(
    rawBook?.metadata?.age_range,
  );

  const rawPages = rawBook?.pages || [];
  const pageCount =
    rawBook?.metadata?.digital_page_count || rawPages.length || 12;
  const readMinutes = estimateReadMinutes(pageCount, rawPages);

  const rawAccess = (
    rawBook?.metadata?.access ||
    rawBook?.access ||
    "free"
  ).toLowerCase();
  const accessLevel: AccessLevel = rawAccess === "paid" ? "paid" : "free";

  const stem = fileStem(title);
  const hasEpub = await fileExists(path.join(bookDir, "build", `${stem}.epub`));
  const format: BookFormat = hasEpub ? "both" : "pdf";

  const [coverPath, heroPath] = await Promise.all([
    findLocalCoverPath(bookDir, "cover", title),
    findLocalCoverPath(bookDir, "hero", title),
  ]);

  const { youtubeUrl, youtubeVideoId } = resolveYoutubeLink(rawBook, uploads);

  const storyPreviewPages: StoryPageView[] = await Promise.all(
    rawPages.map(async (p, index) => {
      const pageNum = p.page_number ?? index + 1;
      const illusName =
        p.illustration_file || `page_${String(pageNum).padStart(2, "0")}.png`;
      const hasIllus = await fileExists(
        path.join(bookDir, "illustrations", illusName),
      );
      return {
        page: pageNum,
        title: p.title?.trim() || undefined,
        text: p.text?.trim() || "",
        illustrationUrl: hasIllus
          ? `/api/books/${slug}/pages/${pageNum}`
          : null,
      };
    }),
  );

  const coverAsset = {
    url: `/api/books/${slug}/cover`,
    alt: `${title} cover`,
  };
  const heroAsset = {
    url: heroPath ? `/api/books/${slug}/hero` : `/api/books/${slug}/cover`,
    alt: `${title} illustration`,
  };

  return {
    id: `local-${slug}`,
    slug,
    title,
    subtitle,
    author,
    summary,
    dedication,
    ageGroup,
    ageLabel,
    ageMin,
    ageMax,
    pageCount,
    readMinutes,
    accessLevel,
    format,
    coverTheme: pickCoverTheme(slug),
    palette: extractPalette(blueprint),
    pdfUrl: `/api/books/${slug}/pdf`,
    hasBuiltPdf: Boolean(pdfPath),
    youtubeUrl,
    youtubeVideoId,
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    cover: coverAsset,
    heroImage: heroAsset,
    sampleImage: heroAsset,
    storyPreviewPages:
      storyPreviewPages.length > 0 ? storyPreviewPages : undefined,
    source: "local",
  };
}

async function loadAllLocalBooks(booksDir: string): Promise<BookView[]> {
  try {
    const entries = await fs.readdir(booksDir, { withFileTypes: true });
    const slugs = entries
      .filter((e) => e.isDirectory() && !e.name.startsWith(".") && isValidBookSlug(e.name))
      .map((e) => e.name)
      .sort();

    const loaded = await Promise.all(
      slugs.map((slug) => loadLocalBookBySlug(booksDir, slug)),
    );
    return loaded.filter((b): b is BookView => b !== null);
  } catch {
    return [];
  }
}

function groupS3ObjectsBySlug(
  config: S3Config,
  objects: Array<{ key: string }>,
): Map<string, string[]> {
  const bySlug = new Map<string, string[]>();
  const prefix = config.prefix;

  for (const obj of objects) {
    const rel = prefix && obj.key.startsWith(prefix)
      ? obj.key.slice(prefix.length)
      : obj.key;
    const cleaned = rel.replace(/^\/+/, "");
    if (!cleaned) continue;

    const parts = cleaned.split("/");
    if (parts.length === 1) {
      // Support flat <slug>.pdf / <slug>.png layout in S3 as well
      const ext = path.posix.extname(parts[0]);
      const base = path.posix.basename(parts[0], ext).toLowerCase();
      if (isValidBookSlug(base) && (ext === ".pdf" || ext === ".json" || ext === ".png" || ext === ".jpg")) {
        const list = bySlug.get(base) || [];
        list.push(obj.key);
        bySlug.set(base, list);
      }
      continue;
    }

    const slug = parts[0];
    if (!isValidBookSlug(slug)) continue;
    const list = bySlug.get(slug) || [];
    list.push(obj.key);
    bySlug.set(slug, list);
  }

  return bySlug;
}

function pickBestS3PdfKey(keys: string[], title?: string): string | null {
  const stem = title ? fileStem(title) : undefined;
  let bestKey: string | null = null;
  let bestScore = -1;

  for (const key of keys) {
    const filename = path.posix.basename(key);
    const score = rankPdfName(filename, stem);
    if (score > bestScore) {
      bestScore = score;
      bestKey = key;
    }
  }
  return bestScore > 0 ? bestKey : null;
}

function pickS3CoverKey(
  keys: string[],
  kind: "cover" | "hero",
  title?: string,
): string | null {
  const stem = title ? fileStem(title).toLowerCase() : undefined;
  const imageKeys = keys.filter((k) => /\.(png|jpe?g|webp)$/i.test(k));
  if (imageKeys.length === 0) return null;

  const matchBySuffix = (suffixes: string[]): string | null => {
    for (const suffix of suffixes) {
      const hit = imageKeys.find((k) => k.toLowerCase().endsWith(suffix));
      if (hit) return hit;
    }
    return null;
  };

  if (kind === "hero") {
    return (
      matchBySuffix([
        "illustrations/cover_front.png",
        "cover_front.png",
        "illustrations/page_01.png",
        "hero.jpg",
        "hero.png",
        ...(stem ? [`${stem}_front_cover.png`] : []),
        "cover_front_print.png",
        "cover.jpg",
        "cover.png",
      ]) || imageKeys[0]
    );
  }

  return (
    matchBySuffix([
      ...(stem ? [`${stem}_front_cover.png`] : []),
      "_front_cover.png",
      "cover_front_print.png",
      "cover.jpg",
      "cover.png",
      "cover_front.png",
      "page_01.png",
    ]) || imageKeys[0]
  );
}

async function buildS3BookView(
  config: S3Config,
  slug: string,
  keys: string[],
): Promise<BookView | null> {
  const bookJsonKey = keys.find((k) => k.endsWith("/book.json") || k === `${slug}.json`);
  const blueprintKey = keys.find((k) => k.endsWith("/blueprint.json"));
  const uploadsKey = keys.find((k) => k.endsWith("/youtube/uploads.json"));

  const [rawBook, blueprint, uploads] = await Promise.all([
    bookJsonKey ? getS3Json<RawBookJson>(config, bookJsonKey) : Promise.resolve(null),
    blueprintKey
      ? getS3Json<RawBlueprintJson>(config, blueprintKey)
      : Promise.resolve(null),
    uploadsKey ? getS3Json<RawUploadsJson>(config, uploadsKey) : Promise.resolve(null),
  ]);

  const title = rawBook?.metadata?.title?.trim() || humanizeSlug(slug);
  const pdfKey = pickBestS3PdfKey(keys, title);
  if (!rawBook && !pdfKey) return null;

  const coverKey = pickS3CoverKey(keys, "cover", title);
  const heroKey = pickS3CoverKey(keys, "hero", title) || coverKey;

  const { ageGroup, ageLabel, ageMin, ageMax } = parseAgeRange(
    rawBook?.metadata?.age_range,
  );
  const rawPages = rawBook?.pages || [];
  const pageCount =
    rawBook?.metadata?.digital_page_count || rawPages.length || 12;
  const readMinutes = estimateReadMinutes(pageCount, rawPages);
  const hasEpub = keys.some((k) => k.toLowerCase().endsWith(".epub"));
  const { youtubeUrl, youtubeVideoId } = resolveYoutubeLink(rawBook, uploads);

  const rawAccess = (
    rawBook?.metadata?.access ||
    rawBook?.access ||
    "free"
  ).toLowerCase();
  const accessLevel: AccessLevel = rawAccess === "paid" ? "paid" : "free";

  const coverUrl =
    coverKey && config.publicBaseUrl
      ? getPublicOrPresignedS3Url(config, coverKey)
      : `/api/books/${slug}/cover`;
  const heroUrl =
    heroKey && config.publicBaseUrl
      ? getPublicOrPresignedS3Url(config, heroKey)
      : `/api/books/${slug}/hero`;

  const storyPreviewPages: StoryPageView[] = rawPages.map((p, idx) => {
    const pageNum = p.page_number ?? idx + 1;
    const illusName = (
      p.illustration_file || `page_${String(pageNum).padStart(2, "0")}.png`
    ).toLowerCase();
    const pageKey = keys.find((k) => k.toLowerCase().endsWith(`/${illusName}`));
    return {
      page: pageNum,
      title: p.title?.trim() || undefined,
      text: p.text?.trim() || "",
      illustrationUrl: pageKey
        ? config.publicBaseUrl
          ? getPublicOrPresignedS3Url(config, pageKey)
          : `/api/books/${slug}/pages/${pageNum}`
        : null,
    };
  });

  return {
    id: `s3-${slug}`,
    slug,
    title,
    subtitle: rawBook?.metadata?.subtitle?.trim() || null,
    author: rawBook?.metadata?.author?.trim() || "Giggle & Snooze",
    summary:
      rawBook?.metadata?.blurb?.trim() ||
      rawPages[0]?.text?.trim() ||
      `Read ${title}, an illustrated Giggle & Snooze storybook.`,
    dedication: rawBook?.metadata?.dedication?.trim() || null,
    ageGroup,
    ageLabel,
    ageMin,
    ageMax,
    pageCount,
    readMinutes,
    accessLevel,
    format: hasEpub ? "both" : "pdf",
    coverTheme: pickCoverTheme(slug),
    palette: extractPalette(blueprint),
    pdfUrl:
      pdfKey && config.publicBaseUrl
        ? getPublicOrPresignedS3Url(config, pdfKey)
        : `/api/books/${slug}/pdf`,
    hasBuiltPdf: Boolean(pdfKey),
    youtubeUrl,
    youtubeVideoId,
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    cover: coverUrl ? { url: coverUrl, alt: `${title} cover` } : null,
    heroImage: heroUrl ? { url: heroUrl, alt: `${title} illustration` } : null,
    sampleImage: heroUrl ? { url: heroUrl, alt: `${title} illustration` } : null,
    storyPreviewPages:
      storyPreviewPages.length > 0 ? storyPreviewPages : undefined,
    source: "s3",
  };
}

async function loadAllS3Books(config: S3Config): Promise<BookView[]> {
  // Optional fast manifest: <prefix>catalog.json
  const manifest = await getS3Json<{ books?: BookView[] }>(
    config,
    `${config.prefix}catalog.json`,
  );
  if (manifest?.books && Array.isArray(manifest.books) && manifest.books.length > 0) {
    return manifest.books.map((b) => ({
      ...b,
      pdfUrl: b.pdfUrl || `/api/books/${b.slug}/pdf`,
      youtubeUrl: b.youtubeUrl || YOUTUBE_CHANNEL_URL,
      youtubeVideoId:
        b.youtubeVideoId ?? extractYouTubeVideoId(b.youtubeUrl) ?? null,
      youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
      source: "s3",
    }));
  }

  const objects = await listS3Objects(config, config.prefix);
  const bySlug = groupS3ObjectsBySlug(config, objects);
  const slugs = Array.from(bySlug.keys()).sort();

  const books = await Promise.all(
    slugs.map((slug) => buildS3BookView(config, slug, bySlug.get(slug) || [])),
  );
  return books.filter((b): b is BookView => b !== null);
}

const FALLBACK_CATALOG: BookView[] = [
  {
    id: "catalog-room-on-the-quilt",
    title: "Room on the Quilt",
    subtitle: "A Family Picnic",
    slug: "room-on-the-quilt",
    author: "Giggle & Snooze",
    summary:
      "Nila scoots over for every cousin who comes to the picnic. When Grandma Jaya arrives, three little jackets help the cousins make room for everyone.",
    dedication: "For everyone who has ever scooted over.",
    ageGroup: "3-5",
    ageLabel: "Ages 3–6",
    ageMin: 3,
    ageMax: 6,
    pageCount: 8,
    readMinutes: 4,
    accessLevel: "free",
    format: "both",
    coverTheme: "sunshine",
    pdfUrl: "/api/books/room-on-the-quilt/pdf",
    hasBuiltPdf: false,
    youtubeUrl: "https://www.youtube.com/watch?v=UoeF77T5T2U",
    youtubeVideoId: "UoeF77T5T2U",
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    cover: {
      url: "/assets/hero/quilt-cover.png",
      alt: "Room on the Quilt cover",
    },
    heroImage: {
      url: "/assets/hero/quilt-scene-01.png",
      alt: "Nila sitting on a colorful patchwork quilt under a pear tree",
    },
    sampleImage: {
      url: "/assets/hero/quilt-scene-01.png",
      alt: "Nila sitting on a colorful patchwork quilt under a pear tree",
    },
    storyPreviewPages: [
      {
        page: 1,
        title: "First on the Quilt",
        text: "Nila spread the quilt under the pear tree. She sat right in the middle. There was room for a picnic, and room for company.",
        illustrationUrl: "/assets/hero/quilt-scene-01.png",
      },
      {
        page: 2,
        title: "Room for Rumi",
        text: "Rumi came with a bowl of snap peas. A pea pod slipped out, and Nila caught it. Scoot, scoot. Room for Rumi!",
        illustrationUrl: "/assets/hero/quilt-scene-02.png",
      },
      {
        page: 8,
        title: "All Settled",
        text: "They munched their peas. They shared the orange. Nila leaned against Grandma Jaya. The only thing still scooting was a cloud.",
        illustrationUrl: "/assets/hero/quilt-scene-03.png",
      },
    ],
    source: "catalog",
  },
  {
    id: "catalog-one-bean-for-each-of-us",
    title: "One Bean for Each of Us",
    subtitle: "A Week on the Windowsill",
    slug: "one-bean-for-each-of-us",
    author: "Giggle & Snooze",
    summary:
      "Rafi and his cousin Nila sing to their bean pots every morning. When Nila’s seed sprouts first, a notebook helps them spot the little changes as each bean grows in its own time.",
    dedication: "For everyone who has ever looked twice at a pot of soil.",
    ageGroup: "3-5",
    ageLabel: "Ages 4–7",
    ageMin: 4,
    ageMax: 7,
    pageCount: 8,
    readMinutes: 5,
    accessLevel: "free",
    format: "both",
    coverTheme: "meadow",
    pdfUrl: "/api/books/one-bean-for-each-of-us/pdf",
    hasBuiltPdf: false,
    youtubeUrl: "https://www.youtube.com/watch?v=krYsmfhJQPA",
    youtubeVideoId: "krYsmfhJQPA",
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    heroImage: {
      url: "/assets/story-page.png",
      alt: "Rafi and Nila checking their windowsill bean pots",
    },
    sampleImage: {
      url: "/assets/story-page.png",
      alt: "Rafi and Nila checking their windowsill bean pots",
    },
    storyPreviewPages: [
      {
        page: 1,
        title: "Two Little Clay Pots",
        text: "Every morning on the sunny windowsill, Rafi and his cousin Nila sang to the beans they had tucked into warm dark soil: “Up, up, little bean!”",
      },
      {
        page: 2,
        title: "A Tiny Green Hook",
        text: "On Wednesday morning, Nila gasped—a tiny green stem curved up like a question mark in her pot, while Rafi’s pot still showed only soil and one smooth white pebble.",
      },
      {
        page: 3,
        title: "Growing in Our Own Time",
        text: "Rafi opened his sketching notebook and drew both pots side by side, discovering that quiet waiting has its own small wonders before bedtime.",
      },
    ],
    source: "catalog",
  },
  {
    id: "catalog-the-cloud-who-packed-a-picnic",
    title: "The Cloud Who Packed a Picnic",
    subtitle: "A Gentle Skyward Stroll",
    slug: "the-cloud-who-packed-a-picnic",
    author: "Giggle & Snooze",
    summary:
      "A small fluffy cloud packs sunbeams, soft breezes, and silver raindrops into a wicker basket, looking for just the right meadow to share an afternoon picnic.",
    ageGroup: "3-5",
    ageLabel: "Ages 3–6",
    ageMin: 3,
    ageMax: 6,
    pageCount: 7,
    readMinutes: 4,
    accessLevel: "free",
    format: "both",
    coverTheme: "sky",
    pdfUrl: "/api/books/the-cloud-who-packed-a-picnic/pdf",
    hasBuiltPdf: false,
    youtubeUrl: "https://www.youtube.com/watch?v=noPqapFVlFs",
    youtubeVideoId: "noPqapFVlFs",
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    storyPreviewPages: [
      {
        page: 1,
        title: "Packing the Sky Basket",
        text: "High above the sleepy windmills, Cumulus folded a checkered mist-blanket and tucked three warm sunbeams into his picnic basket.",
      },
      {
        page: 2,
        title: "Room on the Clover Hill",
        text: "Down on Clover Hill, thirsty daisies tilted their petals upward—just the spot for a gentle sprinkle and a golden rainbow.",
      },
    ],
    source: "catalog",
  },
  {
    id: "catalog-the-night-the-lighthouse-hiccupped",
    title: "The Night the Lighthouse Hiccupped",
    subtitle: "A Cozy Harbor Bedtime Tale",
    slug: "the-night-the-lighthouse-hiccupped",
    author: "Giggle & Snooze",
    summary:
      "Instead of its steady golden sweep, the harbor lighthouse begins blinking hic-blink, hic-blink! Little keeper Milo climbs the spiral stairs with warm chamomile tea to soothe the sleepy lantern.",
    ageGroup: "3-5",
    ageLabel: "Ages 4–7",
    ageMin: 4,
    ageMax: 7,
    pageCount: 10,
    readMinutes: 6,
    accessLevel: "free",
    format: "both",
    coverTheme: "sunshine",
    pdfUrl: "/api/books/the-night-the-lighthouse-hiccupped/pdf",
    hasBuiltPdf: false,
    youtubeUrl: "https://www.youtube.com/watch?v=012gp-1eNGY",
    youtubeVideoId: "012gp-1eNGY",
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    storyPreviewPages: [
      {
        page: 1,
        title: "Hic-Blink Over the Harbor",
        text: "Every evening, Old Point Lighthouse swept one long, calm ribbon of gold across the waves—until tonight, when it went hic-blink! and giggled sparks of amber.",
      },
      {
        page: 2,
        title: "Up the Cozy Spiral Stairs",
        text: "Milo tugged on his striped woollen slippers and carried a mug of warm honey breeze up the forty-twowooden steps to check on his tall friend.",
      },
    ],
    source: "catalog",
  },
  {
    id: "catalog-the-library-of-little-things",
    title: "The Library of Little Things",
    subtitle: "Borrowed Wonders & Quiet Corners",
    slug: "the-library-of-little-things",
    author: "Giggle & Snooze",
    summary:
      "Tucked behind the mossy garden wall sits a tiny lending library where woodland neighbors borrow acorn thimbles, seashell echoes, and bedtime stories stamped with a star.",
    ageGroup: "6-8",
    ageLabel: "Ages 5–8",
    ageMin: 5,
    ageMax: 8,
    pageCount: 5,
    readMinutes: 5,
    accessLevel: "free",
    format: "both",
    coverTheme: "berry",
    pdfUrl: "/api/books/the-library-of-little-things/pdf",
    hasBuiltPdf: false,
    youtubeUrl: "https://www.youtube.com/watch?v=TdfUNBHsyuU",
    youtubeVideoId: "TdfUNBHsyuU",
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    storyPreviewPages: [
      {
        page: 1,
        title: "The Star-Stamped Card",
        text: "Behind the third ivy vine stood a cabinet of tiny cedar drawers, each labeled in neat gold ink: Whispering Shells, Lost Buttons, and Stories for Rainy Eves.",
      },
    ],
    source: "catalog",
  },
  {
    id: "catalog-the-snail-mail-express",
    title: "The Snail Mail Express",
    subtitle: "A Whisperwood Hollow Story",
    slug: "the-snail-mail-express",
    author: "Giggle & Snooze",
    summary:
      "In Whisperwood Hollow, eight-year-old Clara and her cottage-shelled snail Barnaby deliver lost forest treasures—proving that slowing down is the secret to noticing what matters most.",
    dedication:
      "For every curious traveler who knows that the slowest path has the most wonders to show.",
    ageGroup: "6-8",
    ageLabel: "Ages 6–8",
    ageMin: 6,
    ageMax: 8,
    pageCount: 20,
    readMinutes: 8,
    accessLevel: "free",
    format: "both",
    coverTheme: "meadow",
    pdfUrl: "/api/books/the-snail-mail-express/pdf",
    hasBuiltPdf: false,
    youtubeUrl: YOUTUBE_CHANNEL_URL,
    youtubeVideoId: null,
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    storyPreviewPages: [
      {
        page: 1,
        title: "Welcome to the Snail Mail Express",
        text: "Beneath the mossy roots of the Great Whisperwood Oak stood the smallest, slowest post office in the forest: THE SNAIL MAIL EXPRESS — NO RUSH, NO FUSS, ALWAYS DELIVERED.",
      },
      {
        page: 2,
        title: "Three Unaddressed Parcels",
        text: "Inside the acorn drop-box waited a silver dewdrop thimble, a ticking acorn watch, and a birch-bark wind-chime scroll humming in the morning breeze.",
      },
    ],
    source: "catalog",
  },
  {
    id: "catalog-jack-and-the-topsy-turvy-dream",
    title: "Jack and the Topsy-Turvy Dream",
    subtitle: "A Cozy Bedtime Adventure",
    slug: "jack-and-the-topsy-turvy-dream",
    author: "Giggle & Snooze",
    summary:
      "When Jack flips his pillow upside down for the cool side, his bedroom quilt sails gently into a topsy-turvy dreamland where moonbeams hum lullabies and slippers dance softly.",
    ageGroup: "3-5",
    ageLabel: "Ages 3–6",
    ageMin: 3,
    ageMax: 6,
    pageCount: 10,
    readMinutes: 5,
    accessLevel: "free",
    format: "both",
    coverTheme: "sky",
    pdfUrl: "/api/books/jack-and-the-topsy-turvy-dream/pdf",
    hasBuiltPdf: false,
    youtubeUrl: YOUTUBE_CHANNEL_URL,
    youtubeVideoId: null,
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    storyPreviewPages: [
      {
        page: 1,
        title: "The Cool Side of the Pillow",
        text: "One flip of the pillow—whoosh!—and the stars outside Jack’s window traded places with the fireflies in the garden.",
      },
    ],
    source: "catalog",
  },
];

function getFallbackCatalogWithCovers(): BookView[] {
  return FALLBACK_CATALOG.map((book) => ({
    ...book,
    cover: book.cover ?? {
      url: `/api/books/${book.slug}/cover`,
      alt: `${book.title} cover`,
    },
    heroImage: book.heroImage ?? {
      url: `/api/books/${book.slug}/hero`,
      alt: `${book.title} illustration`,
    },
  }));
}

export async function getBooksCatalog(): Promise<{
  books: BookView[];
  source: BookSource;
}> {
  const s3Config = getS3Config();
  if (s3Config) {
    try {
      const s3Books = await loadAllS3Books(s3Config);
      if (s3Books.length > 0) {
        return { books: s3Books, source: "s3" };
      }
    } catch (err) {
      console.error("[books-repository] Failed to load books from S3:", err);
      if (process.env.BOOKS_STORAGE_DRIVER?.trim().toLowerCase() === "s3") {
        return { books: [], source: "s3" };
      }
    }
  }

  const localDir = await resolveLocalBooksDir();
  if (localDir) {
    const localBooks = await loadAllLocalBooks(localDir);
    if (localBooks.length > 0) {
      return { books: localBooks, source: "local" };
    }
  }

  return { books: getFallbackCatalogWithCovers(), source: "catalog" };
}

export async function getPublishedBooks(): Promise<BookView[]> {
  const { books } = await getBooksCatalog();
  return books;
}

export async function getBookBySlug(slug: string): Promise<BookView | null> {
  if (!isValidBookSlug(slug)) return null;

  const s3Config = getS3Config();
  if (s3Config) {
    try {
      const objects = await listS3Objects(
        s3Config,
        `${s3Config.prefix}${slug}/`,
      );
      if (objects.length > 0) {
        const book = await buildS3BookView(
          s3Config,
          slug,
          objects.map((o) => o.key),
        );
        if (book) return book;
      }
    } catch (err) {
      console.error(`[books-repository] S3 lookup failed for ${slug}:`, err);
    }
  }

  const localDir = await resolveLocalBooksDir();
  if (localDir) {
    const localBook = await loadLocalBookBySlug(localDir, slug);
    if (localBook) return localBook;
  }

  return (
    getFallbackCatalogWithCovers().find((book) => book.slug === slug) ?? null
  );
}

function parseByteRange(
  rangeHeader: string | null,
  totalSize: number,
): { start: number; end: number } | null {
  if (!rangeHeader || !rangeHeader.startsWith("bytes=") || totalSize <= 0) {
    return null;
  }
  const spec = rangeHeader.slice(6).split(",")[0]?.trim();
  if (!spec) return null;
  const [startStr, endStr] = spec.split("-");
  let start: number;
  let end: number;

  if (startStr === "") {
    const suffix = Number(endStr);
    if (!Number.isFinite(suffix) || suffix <= 0) return null;
    start = Math.max(0, totalSize - suffix);
    end = totalSize - 1;
  } else {
    start = Number(startStr);
    end = endStr ? Number(endStr) : totalSize - 1;
  }

  if (
    !Number.isFinite(start) ||
    !Number.isFinite(end) ||
    start < 0 ||
    start >= totalSize ||
    end < start
  ) {
    return null;
  }
  return { start, end: Math.min(end, totalSize - 1) };
}

async function streamLocalFileResponse(
  filePath: string,
  contentType: string,
  options: {
    rangeHeader?: string | null;
    inlineFilename?: string;
    cacheControl?: string;
  } = {},
): Promise<Response> {
  const stat = await fs.stat(filePath);
  const totalSize = stat.size;
  const headers = new Headers({
    "Content-Type": contentType,
    "Accept-Ranges": "bytes",
    "Cache-Control": options.cacheControl || "public, max-age=300",
  });
  if (options.inlineFilename) {
    headers.set(
      "Content-Disposition",
      `inline; filename="${options.inlineFilename.replace(/"/g, "")}"`,
    );
  }

  const range = parseByteRange(options.rangeHeader ?? null, totalSize);
  if (range) {
    const chunkSize = range.end - range.start + 1;
    headers.set("Content-Length", String(chunkSize));
    headers.set(
      "Content-Range",
      `bytes ${range.start}-${range.end}/${totalSize}`,
    );
    const nodeStream = createReadStream(filePath, {
      start: range.start,
      end: range.end,
    });
    const webStream = Readable.toWeb(nodeStream) as ReadableStream;
    return new Response(webStream, { status: 206, headers });
  }

  headers.set("Content-Length", String(totalSize));
  const nodeStream = createReadStream(filePath);
  const webStream = Readable.toWeb(nodeStream) as ReadableStream;
  return new Response(webStream, { status: 200, headers });
}

export async function resolveBookPdfResponse(
  slug: string,
  request: Request,
): Promise<Response> {
  if (!isValidBookSlug(slug)) {
    return Response.json({ error: "Invalid book slug" }, { status: 400 });
  }

  const rangeHeader = request.headers.get("range");
  const s3Config = getS3Config();

  if (s3Config) {
    try {
      const objects = await listS3Objects(
        s3Config,
        `${s3Config.prefix}${slug}/`,
      );
      const bookJsonKey = objects.find((o) => o.key.endsWith("/book.json"))?.key;
      const rawBook = bookJsonKey
        ? await getS3Json<RawBookJson>(s3Config, bookJsonKey)
        : null;
      const pdfKey = pickBestS3PdfKey(
        objects.map((o) => o.key),
        rawBook?.metadata?.title,
      );

      if (pdfKey) {
        if (s3Config.deliveryMode === "redirect") {
          return Response.redirect(
            getPublicOrPresignedS3Url(s3Config, pdfKey),
            302,
          );
        }
        const upstream = await s3Fetch(s3Config, pdfKey, {
          method: "GET",
          range: rangeHeader,
        });
        if (upstream.ok || upstream.status === 206) {
          const headers = new Headers({
            "Content-Type": "application/pdf",
            "Content-Disposition": `inline; filename="${slug}.pdf"`,
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=600",
          });
          const passthrough = [
            "content-length",
            "content-range",
            "etag",
            "last-modified",
          ];
          for (const h of passthrough) {
            const v = upstream.headers.get(h);
            if (v) headers.set(h, v);
          }
          return new Response(upstream.body, {
            status: upstream.status,
            headers,
          });
        }
      }
    } catch (err) {
      console.error(`[books-repository] S3 PDF fetch error for ${slug}:`, err);
    }
  }

  const localDir = await resolveLocalBooksDir();
  if (localDir) {
    const bookDir = path.join(localDir, slug);
    const rawBook = await readJsonFile<RawBookJson>(
      path.join(bookDir, "book.json"),
    );
    const pdfPath = await findBestLocalPdf(bookDir, rawBook?.metadata?.title);
    if (pdfPath) {
      return streamLocalFileResponse(pdfPath, "application/pdf", {
        rangeHeader,
        inlineFilename: path.basename(pdfPath),
        cacheControl: "no-cache",
      });
    }
  }

  // Synthesize a multi-page readable PDF when the book has metadata/pages but no built .pdf yet
  const book = await getBookBySlug(slug);
  if (!book) {
    return Response.json({ error: "Book not found" }, { status: 404 });
  }

  const pdfBytes = generateStorybookPdf(book);
  return new Response(Buffer.from(pdfBytes), {
    status: 200,
    headers: {
      "Content-Type": "application/pdf",
      "Content-Disposition": `inline; filename="${slug}.pdf"`,
      "Content-Length": String(pdfBytes.byteLength),
      "Cache-Control": "no-cache",
    },
  });
}

export async function resolveBookImageResponse(
  slug: string,
  target: "cover" | "hero" | { page: number },
): Promise<Response> {
  if (!isValidBookSlug(slug)) {
    return Response.json({ error: "Invalid book slug" }, { status: 400 });
  }

  const s3Config = getS3Config();
  if (s3Config) {
    try {
      const objects = await listS3Objects(
        s3Config,
        `${s3Config.prefix}${slug}/`,
      );
      const keys = objects.map((o) => o.key);
      let assetKey: string | null = null;

      if (typeof target === "object") {
        const padded = String(target.page).padStart(2, "0");
        assetKey =
          keys.find((k) =>
            new RegExp(`page[_-]0?${target.page}\\.(png|jpe?g|webp)$`, "i").test(
              k,
            ),
          ) ||
          keys.find((k) => k.toLowerCase().endsWith(`page_${padded}.png`)) ||
          null;
      } else {
        const bookJsonKey = keys.find((k) => k.endsWith("/book.json"));
        const rawBook = bookJsonKey
          ? await getS3Json<RawBookJson>(s3Config, bookJsonKey)
          : null;
        assetKey = pickS3CoverKey(keys, target, rawBook?.metadata?.title);
      }

      if (assetKey) {
        if (s3Config.deliveryMode === "redirect") {
          return Response.redirect(
            getPublicOrPresignedS3Url(s3Config, assetKey),
            302,
          );
        }
        const upstream = await s3Fetch(s3Config, assetKey, { method: "GET" });
        if (upstream.ok) {
          const ext = path.posix.extname(assetKey).toLowerCase();
          const contentType =
            upstream.headers.get("content-type") ||
            MIME_BY_EXT[ext] ||
            "image/png";
          return new Response(upstream.body, {
            status: 200,
            headers: {
              "Content-Type": contentType,
              "Cache-Control": "public, max-age=1800",
            },
          });
        }
      }
    } catch (err) {
      console.error(`[books-repository] S3 image fetch error for ${slug}:`, err);
    }
  }

  const localDir = await resolveLocalBooksDir();
  if (localDir) {
    const bookDir = path.join(localDir, slug);
    let imagePath: string | null = null;

    if (typeof target === "object") {
      const padded = String(target.page).padStart(2, "0");
      const rawBook = await readJsonFile<RawBookJson>(
        path.join(bookDir, "book.json"),
      );
      const pageEntry = rawBook?.pages?.find(
        (p) => p.page_number === target.page,
      );
      const candidates = [
        ...(pageEntry?.illustration_file
          ? [path.join(bookDir, "illustrations", pageEntry.illustration_file)]
          : []),
        path.join(bookDir, "illustrations", `page_${padded}.png`),
        path.join(bookDir, "illustrations", `page_${padded}.jpg`),
      ];
      for (const candidate of candidates) {
        if (await fileExists(candidate)) {
          imagePath = candidate;
          break;
        }
      }
    } else {
      const rawBook = await readJsonFile<RawBookJson>(
        path.join(bookDir, "book.json"),
      );
      imagePath = await findLocalCoverPath(
        bookDir,
        target,
        rawBook?.metadata?.title,
      );
    }

    if (imagePath) {
      const ext = path.extname(imagePath).toLowerCase();
      const contentType = MIME_BY_EXT[ext] || "image/png";
      return streamLocalFileResponse(imagePath, contentType, {
        cacheControl: "public, max-age=300",
      });
    }
  }

  if (target === "cover" || target === "hero") {
    const book = await getBookBySlug(slug);
    if (book) {
      const svg = generateSvgBookCover(book, target);
      return new Response(svg, {
        status: 200,
        headers: {
          "Content-Type": "image/svg+xml; charset=utf-8",
          "Cache-Control": "public, max-age=300",
        },
      });
    }
  }

  return Response.json({ error: "Book artwork not found" }, { status: 404 });
}
