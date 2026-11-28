"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import {
  BookIcon,
  ExpandIcon,
  ExternalLinkIcon,
  MinimizeIcon,
  PlayIcon,
  YouTubeIcon,
} from "@/components/ui/icons";
import {
  type BookView,
  formatAgeLabel,
  YOUTUBE_CHANNEL_HANDLE,
  YOUTUBE_CHANNEL_URL,
} from "@/lib/books";

type ViewMode = "book" | "video";

export function BookPdfReader({ initialBook }: { initialBook: BookView }) {
  const [book, setBook] = useState<BookView>(initialBook);
  const [mode, setMode] = useState<ViewMode>("book");
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function syncBook() {
      try {
        const res = await fetch(`/api/books/${initialBook.slug}`, {
          cache: "no-store",
        });
        if (!res.ok) return;
        const payload = (await res.json()) as { book?: BookView };
        if (!cancelled && payload.book) {
          setBook(payload.book);
        }
      } catch {
        // Keep initial SSR book data
      }
    }
    void syncBook();
    return () => {
      cancelled = true;
    };
  }, [initialBook.slug]);

  useEffect(() => {
    function onFullscreenChange() {
      setIsFullscreen(Boolean(document.fullscreenElement));
    }
    document.addEventListener("fullscreenchange", onFullscreenChange);
    return () =>
      document.removeEventListener("fullscreenchange", onFullscreenChange);
  }, []);

  async function toggleFullscreen() {
    const el = containerRef.current;
    if (!el) return;
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else if (el.requestFullscreen) {
        await el.requestFullscreen();
      }
    } catch {
      // Ignore if blocked by browser policy
    }
  }

  const readerSrc = `${book.pdfUrl}#view=Fit&pagemode=none&navpanes=0&toolbar=1`;
  const youtubeHref = book.youtubeUrl || YOUTUBE_CHANNEL_URL;
  const coverUrl = book.cover?.url ?? `/api/books/${book.slug}/cover`;

  return (
    <div
      ref={containerRef}
      className="flex h-dvh w-full flex-col overflow-hidden bg-[#12333a] text-white"
    >
      {/* Compact Full-Screen Reader Header Bar */}
      <header className="flex h-15 shrink-0 items-center justify-between gap-3 border-b border-white/10 bg-[#0f2b31] px-3 sm:px-5">
        <div className="flex min-w-0 items-center gap-3">
          <Link
            href="/books"
            className="inline-flex h-10 shrink-0 items-center gap-1.5 rounded-full bg-white/10 px-3.5 text-xs font-black text-white transition hover:bg-[#ffd664] hover:text-[#173f47]"
          >
            ← <span className="hidden sm:inline">All Books</span>
          </Link>

          <div
            style={{ aspectRatio: "1 / 1" }}
            className="hidden size-9 shrink-0 overflow-hidden rounded-lg border border-white/15 bg-white/10 sm:block"
          >
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={coverUrl}
              alt={`${book.title} cover`}
              className="h-full w-full object-cover"
            />
          </div>

          <div className="min-w-0">
            <h1 className="truncate text-sm font-black tracking-tight text-white sm:text-base">
              {book.title}
            </h1>
            <p className="hidden truncate text-[11px] font-bold text-white/65 md:block">
              by {book.author} • {formatAgeLabel(book)} • {book.pageCount} pages
            </p>
          </div>
        </div>

        {/* Right Controls: Mode Toggle + YouTube Links + OS Fullscreen */}
        <div className="flex shrink-0 items-center gap-2">
          {book.youtubeVideoId && (
            <div
              className="hidden items-center rounded-full bg-white/10 p-1 sm:flex"
              role="tablist"
              aria-label="Story view mode"
            >
              <button
                type="button"
                role="tab"
                aria-selected={mode === "book"}
                onClick={() => setMode("book")}
                className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-black transition ${
                  mode === "book"
                    ? "bg-[#ffd664] text-[#173f47]"
                    : "text-white/85 hover:text-white"
                }`}
              >
                <BookIcon className="size-3.5" /> Read
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === "video"}
                onClick={() => setMode("video")}
                className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-black transition ${
                  mode === "video"
                    ? "bg-[#ef6d4f] text-white"
                    : "text-white/85 hover:text-white"
                }`}
              >
                <PlayIcon className="size-3.5" /> Video
              </button>
            </div>
          )}

          <a
            href={youtubeHref}
            target="_blank"
            rel="noreferrer"
            className="inline-flex h-10 items-center gap-1.5 rounded-full bg-[#ef6d4f] px-3.5 text-xs font-black text-white shadow-[0_3px_0_#c84f36] transition hover:-translate-y-0.5 sm:px-4"
            title={
              book.youtubeVideoId
                ? `Watch "${book.title}" on YouTube`
                : `Watch on ${YOUTUBE_CHANNEL_HANDLE}`
            }
          >
            <YouTubeIcon className="size-4" />
            <span className="hidden sm:inline">
              {book.youtubeVideoId ? "Watch on YouTube" : YOUTUBE_CHANNEL_HANDLE}
            </span>
            <ExternalLinkIcon className="size-3.5 opacity-85" />
          </a>

          {book.youtubeVideoId && (
            <a
              href={YOUTUBE_CHANNEL_URL}
              target="_blank"
              rel="noreferrer"
              className="hidden h-10 items-center gap-1.5 rounded-full bg-white/10 px-3.5 text-xs font-bold text-white transition hover:bg-white/20 lg:inline-flex"
              title={`Visit ${YOUTUBE_CHANNEL_HANDLE} channel`}
            >
              {YOUTUBE_CHANNEL_HANDLE}
            </a>
          )}

          <button
            type="button"
            onClick={toggleFullscreen}
            className="inline-flex h-10 items-center gap-1.5 rounded-full bg-white/12 px-3 text-xs font-black text-[#ffd664] transition hover:bg-white/22"
            aria-label={isFullscreen ? "Exit full screen" : "Full screen"}
            title={isFullscreen ? "Exit full screen" : "Full screen"}
          >
            {isFullscreen ? (
              <MinimizeIcon className="size-4" />
            ) : (
              <ExpandIcon className="size-4" />
            )}
            <span className="hidden md:inline">
              {isFullscreen ? "Exit" : "Full screen"}
            </span>
          </button>
        </div>
      </header>

      {/* Full-Size Edge-to-Edge Reader Viewport */}
      <div className="relative min-h-0 flex-1 w-full bg-[#1a434c]">
        {mode === "book" ? (
          <>
            {!loaded && (
              <div className="pointer-events-none absolute inset-0 z-0 flex flex-col items-center justify-center gap-3 text-white/80">
                <div className="size-10 animate-spin rounded-full border-4 border-white/20 border-t-[#ffd664]" />
                <p className="text-sm font-bold">Opening {book.title}…</p>
              </div>
            )}
            <object
              data={readerSrc}
              type="application/pdf"
              aria-label={book.title}
              onLoad={() => setLoaded(true)}
              className="relative z-10 h-full w-full"
            >
              <iframe
                src={readerSrc}
                title={book.title}
                onLoad={() => setLoaded(true)}
                className="h-full w-full border-0"
              />
            </object>
          </>
        ) : (
          book.youtubeVideoId && (
            <iframe
              src={`https://www.youtube-nocookie.com/embed/${book.youtubeVideoId}?rel=0`}
              title={`${book.title} video`}
              allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
              allowFullScreen
              className="h-full w-full border-0 bg-black"
            />
          )
        )}
      </div>
    </div>
  );
}
