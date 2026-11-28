"use client";

import Link from "next/link";
import { useState } from "react";

import { ArrowIcon, BookIcon, YouTubeIcon } from "@/components/ui/icons";
import {
  type BookView,
  type CoverTheme,
  formatAgeLabel,
  YOUTUBE_CHANNEL_HANDLE,
} from "@/lib/books";

const COVER_THEMES: Record<CoverTheme, string> = {
  sky: "from-[#bfe8ff] via-[#e1f5ff] to-[#fff0c7]",
  berry: "from-[#f3c6df] via-[#fde7d8] to-[#fff1af]",
  meadow: "from-[#bde7c1] via-[#e5f5c8] to-[#fff1b8]",
  sunshine: "from-[#ffd574] via-[#ffeebd] to-[#d8f2ee]",
};

export function BookCard({
  book,
  featured = false,
}: {
  book: BookView;
  featured?: boolean;
}) {
  const [imgFailed, setImgFailed] = useState(false);
  const coverUrl =
    book.cover?.url ?? book.heroImage?.url ?? `/api/books/${book.slug}/cover`;
  const showCover = Boolean(coverUrl) && !imgFailed;
  const theme = COVER_THEMES[book.coverTheme ?? "sky"];

  return (
    <article className="group relative flex min-w-0 flex-col">
      <Link href={`/books/${book.slug}`} className="block">
        <div
          style={{ aspectRatio: featured ? "4 / 3" : "1 / 1" }}
          className={`relative w-full overflow-hidden rounded-[26px] border border-[#173f47]/10 bg-gradient-to-br ${theme} ${
            featured ? "aspect-[4/3]" : "aspect-square"
          } shadow-[0_16px_38px_rgba(23,63,71,.14)] transition duration-300 group-hover:-translate-y-2 group-hover:shadow-[0_24px_48px_rgba(23,63,71,.2)]`}
        >
          {/* Subtle hardcover book spine highlight */}
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-y-0 left-0 z-10 w-3 bg-gradient-to-r from-black/15 via-white/25 to-transparent"
          />

          {showCover ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img
              src={coverUrl}
              alt={book.cover?.alt ?? `${book.title} cover`}
              loading="lazy"
              decoding="async"
              className="h-full w-full object-cover transition duration-500 group-hover:scale-[1.03]"
              onError={() => setImgFailed(true)}
            />
          ) : (
            <div className="absolute inset-0 flex flex-col justify-between p-7">
              <div className="flex size-12 items-center justify-center rounded-full bg-white/75 text-[#173f47]">
                <BookIcon className="size-6" />
              </div>
              <div className="relative z-10">
                <p className="mb-2 text-xs font-black uppercase tracking-[.18em] text-[#173f47]/60">
                  {formatAgeLabel(book)}
                </p>
                <h3 className="max-w-[12ch] text-2xl font-black leading-[.98] tracking-[-.04em] text-[#173f47] sm:text-3xl">
                  {book.title}
                </h3>
              </div>
            </div>
          )}
        </div>

        <div className="flex items-start justify-between gap-3 px-1 pt-4">
          <div className="min-w-0">
            <div className="mb-1.5 flex flex-wrap items-center gap-1.5">
              <span className="rounded-full bg-[#eef8f6] px-2.5 py-0.5 text-[11px] font-black uppercase tracking-wider text-[#173f47]">
                {formatAgeLabel(book)}
              </span>
              <span className="rounded-full bg-[#ffd664]/55 px-2.5 py-0.5 text-[11px] font-black uppercase tracking-wider text-[#173f47]">
                {book.pageCount} pages
              </span>
            </div>
            <h3 className="line-clamp-2 text-xl font-black leading-snug tracking-[-.025em] text-[#173f47] transition group-hover:text-[#ef6d4f]">
              {book.title}
            </h3>
            <p className="mt-1 text-sm font-semibold text-[#5e7478]">
              by {book.author} • {book.readMinutes} min
            </p>
          </div>
          <span
            className="mt-1 grid size-10 shrink-0 place-items-center rounded-full bg-[#f0f5e7] text-[#173f47] transition group-hover:bg-[#ffd664]"
            aria-hidden="true"
          >
            <ArrowIcon className="size-5" />
          </span>
        </div>
      </Link>

      <div className="mt-3 flex items-center gap-2 px-1">
        <Link
          href={`/books/${book.slug}`}
          className="inline-flex items-center gap-1.5 rounded-full bg-[#eef8f6] px-3.5 py-1.5 text-xs font-black text-[#173f47] transition hover:bg-[#ffd664]"
        >
          <BookIcon className="size-3.5" /> Read book
        </Link>
        {book.youtubeUrl && (
          <a
            href={book.youtubeUrl}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1.5 rounded-full border border-[#173f47]/12 bg-white px-3.5 py-1.5 text-xs font-black text-[#173f47] transition hover:border-[#ef6d4f]/40 hover:text-[#ef6d4f]"
            title={
              book.youtubeVideoId
                ? `Watch "${book.title}" read-aloud on YouTube`
                : `Watch on ${YOUTUBE_CHANNEL_HANDLE}`
            }
          >
            <YouTubeIcon className="size-3.5 text-[#ef6d4f]" />
            {book.youtubeVideoId ? "Watch video" : "YouTube"}
          </a>
        )}
      </div>
    </article>
  );
}
