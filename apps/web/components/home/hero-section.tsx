"use client";

import Image from "next/image";
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";

import { CheckFeature } from "@/components/ui/badges";
import { ButtonLink } from "@/components/ui/button";
import {
  ArrowIcon,
  BookIcon,
  PauseIcon,
  PlayIcon,
  SparkleIcon,
  YouTubeIcon,
} from "@/components/ui/icons";
import {
  type BookView,
  formatAgeLabel,
  YOUTUBE_CHANNEL_HANDLE,
  YOUTUBE_CHANNEL_URL,
} from "@/lib/books";

const SCENE_INTERVAL_MS = 6500;
const HERO_BOOK_SLUG = "room-on-the-quilt";

type CuratedScene = {
  id: string;
  pageBadge: string;
  shortLabel: string;
  title: string;
  excerpt: string;
  imageUrl: string;
  imageAlt: string;
  haloClass: string;
  frameGradient: string;
};

const CURATED_BOOK_SCENES: CuratedScene[] = [
  {
    id: "scene-pear-tree",
    pageBadge: "Page 01 of 08",
    shortLabel: "Under the Pear Tree",
    title: "First on the Quilt",
    excerpt:
      "“Nila spread the quilt under the pear tree. She sat right in the middle—there was room for a picnic, and room for company.”",
    imageUrl: "/assets/hero/quilt-scene-01.png",
    imageAlt:
      "Nila sitting happily in the middle of a colorful patchwork quilt under a blossoming pear tree",
    haloClass: "bg-[#ffd664]/45",
    frameGradient: "from-[#ffe38e] via-[#fff5d6] to-[#dff5f2]",
  },
  {
    id: "scene-snap-peas",
    pageBadge: "Page 02 of 08",
    shortLabel: "Flying Snap Pea",
    title: "Scoot, Scoot — Room for Rumi!",
    excerpt:
      "“Rumi came with a bowl of snap peas. A pea pod slipped out, and Nila caught it. Scoot, scoot. Room for Rumi!”",
    imageUrl: "/assets/hero/quilt-scene-02.png",
    imageAlt:
      "Nila catching a tumbling green snap pea pod in mid-air while Rumi laughs holding a bowl of peas",
    haloClass: "bg-[#bfe8ff]/55",
    frameGradient: "from-[#cbeeff] via-[#eef9ff] to-[#fff3cc]",
  },
  {
    id: "scene-all-settled",
    pageBadge: "Page 08 of 08",
    shortLabel: "Room for Everyone",
    title: "All Settled with Grandma Jaya",
    excerpt:
      "“They munched their peas and shared the orange. Nila leaned against Grandma Jaya—the only thing still scooting was a cloud.”",
    imageUrl: "/assets/hero/quilt-scene-03.png",
    imageAlt:
      "Four cousins and Grandma Jaya cuddled together under the pear tree sharing orange slices and lemonade",
    haloClass: "bg-[#f7c9dc]/55",
    frameGradient: "from-[#f7c9dc] via-[#fde9df] to-[#e4f6e9]",
  },
];

export function HeroSection({
  books = [],
  featured,
}: {
  books?: BookView[];
  featured?: BookView;
}) {
  const heroBook = useMemo(() => {
    return (
      books.find((book) => book.slug === HERO_BOOK_SLUG) ??
      (featured?.slug === HERO_BOOK_SLUG ? featured : undefined)
    );
  }, [books, featured]);

  const [activeSceneIndex, setActiveSceneIndex] = useState(0);
  const [carouselPaused, setCarouselPaused] = useState(false);
  const [videoPlaying, setVideoPlaying] = useState(true);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const pointerStartX = useRef<number | null>(null);

  const sceneCount = CURATED_BOOK_SCENES.length;
  const safeIndex = activeSceneIndex % sceneCount;
  const activeScene = CURATED_BOOK_SCENES[safeIndex];

  const bookTitle = heroBook?.title ?? "Room on the Quilt";
  const bookAge = heroBook ? formatAgeLabel(heroBook) : "Ages 3–6";
  const bookReadMinutes = heroBook?.readMinutes ?? 4;
  const bookHref = `/books/${heroBook?.slug ?? HERO_BOOK_SLUG}`;
  const bookYoutubeHref = heroBook?.youtubeUrl || YOUTUBE_CHANNEL_URL;

  // Respect prefers-reduced-motion on initial mount for the background video
  useEffect(() => {
    if (typeof window === "undefined") return;
    const media = window.matchMedia("(prefers-reduced-motion: reduce)");
    if (media.matches) {
      videoRef.current?.pause();
      setVideoPlaying(false);
    }
  }, []);

  // Gentle auto-advance across the 3 curated book illustrations
  useEffect(() => {
    if (carouselPaused) return;
    const prefersReducedMotion =
      typeof window !== "undefined" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (prefersReducedMotion) return;

    const timer = window.setInterval(() => {
      setActiveSceneIndex((prev) => (prev + 1) % sceneCount);
    }, SCENE_INTERVAL_MS);

    return () => window.clearInterval(timer);
  }, [carouselPaused, safeIndex, sceneCount]);

  function toggleBackdropVideo() {
    const video = videoRef.current;
    if (!video) return;
    if (video.paused) {
      void video.play().catch(() => {});
      setVideoPlaying(true);
    } else {
      video.pause();
      setVideoPlaying(false);
    }
  }

  function stepScene(delta: number) {
    setActiveSceneIndex((prev) => (prev + delta + sceneCount) % sceneCount);
  }

  return (
    <section className="relative isolate overflow-hidden bg-[#fffdf8]">
      {/* Cozy Bedtime Ambient Video Backdrop + Warm Cream Editorial Veils */}
      <div
        className="pointer-events-none absolute inset-0 -z-10 overflow-hidden"
        aria-hidden="true"
      >
        <video
          ref={videoRef}
          autoPlay
          muted
          loop
          playsInline
          preload="metadata"
          poster="/assets/hero/bedtime-poster.jpg"
          onPlay={() => setVideoPlaying(true)}
          onPause={() => setVideoPlaying(false)}
          className="h-full w-full scale-[1.03] object-cover object-[64%_center] opacity-55 saturate-[1.08] transition-opacity duration-700"
        >
          <source src="/assets/hero/bedtime-backdrop.mp4" type="video/mp4" />
        </video>

        {/* Directional warm-paper veil: keeps left headline ultra-crisp on cream while letting the cozy reading-nook motion glow through on the right */}
        <div className="absolute inset-0 bg-gradient-to-r from-[#fffdf8]/95 via-[#fffdf8]/82 to-[#fffdf8]/42 max-lg:via-[#fffdf8]/88 max-lg:to-[#fffdf8]/72" />

        {/* Top & bottom soft feathering into header and trust strip */}
        <div className="absolute inset-0 bg-gradient-to-b from-[#fffdf8]/75 via-transparent to-[#fffdf8]/92" />

        {/* Signature mint & sunshine washes */}
        <div className="absolute inset-0 bg-[radial-gradient(circle_at_85%_16%,rgba(223,245,242,0.62)_0,transparent_38%),radial-gradient(circle_at_10%_82%,rgba(255,214,100,0.34)_0,transparent_32%)]" />
      </div>

      <div className="relative mx-auto grid min-h-[720px] max-w-[1440px] items-center gap-12 px-5 py-12 sm:px-8 lg:grid-cols-[.88fr_1.12fr] lg:gap-14 lg:px-12 lg:py-20">
        {/* Left Column: Editorial Brand Story & Tactile CTAs */}
        <div className="relative z-10">
          <div className="mb-5 flex flex-wrap items-center gap-3">
            <span className="inline-flex items-center gap-2 rounded-full border border-[#173f47]/12 bg-white/92 px-4 py-2 text-xs font-black uppercase tracking-[.15em] text-[#173f47] shadow-sm backdrop-blur-sm">
              <SparkleIcon className="size-4 text-[#f4ad3d]" /> Stories for
              little dreamers
            </span>
            <span className="font-hand text-base text-[#ef6d4f] sm:text-lg">
              ✨ Cozy bedtime & daytime tales
            </span>
          </div>

          <h1 className="max-w-[650px] text-[clamp(3.25rem,6.4vw,6.35rem)] font-black leading-[.89] tracking-[-.07em] text-[#173f47]">
            Big stories for{" "}
            <span className="relative inline-block text-[#ef6d4f]">
              little minds
              <span className="absolute -bottom-2 left-1 h-2.5 w-[96%] -rotate-1 rounded-full bg-[#ffd664]" />
            </span>
          </h1>

          <p className="mt-7 max-w-xl text-lg font-semibold leading-8 text-[#3e5a5f]">
            Turn illustrated storybook pages right in your browser, or snuggle
            up with gentle read-aloud episodes on our{" "}
            <a
              href={YOUTUBE_CHANNEL_URL}
              target="_blank"
              rel="noreferrer"
              className="font-black text-[#173f47] underline decoration-[#ffd664] decoration-4 underline-offset-4 transition hover:text-[#ef6d4f]"
            >
              {YOUTUBE_CHANNEL_HANDLE} YouTube channel
            </a>
            .
          </p>

          <div className="mt-8 flex flex-wrap items-center gap-4">
            <ButtonLink href={bookHref} variant="primary">
              <BookIcon className="size-5" /> Read “{bookTitle}”{" "}
              <ArrowIcon className="size-5" />
            </ButtonLink>
            <ButtonLink
              href={YOUTUBE_CHANNEL_URL}
              variant="secondary"
              external
              className="bg-white/95 backdrop-blur-sm"
            >
              <YouTubeIcon className="size-5 text-[#ef6d4f]" /> Watch{" "}
              {YOUTUBE_CHANNEL_HANDLE}
            </ButtonLink>
          </div>

          <div className="mt-8 flex flex-wrap items-center gap-x-6 gap-y-3 text-sm font-bold text-[#425f64]">
            <CheckFeature>Instant story reader</CheckFeature>
            <CheckFeature>YouTube read-alouds</CheckFeature>
            <CheckFeature>Ages 0–12</CheckFeature>
          </div>

          {/* Subtle Ambient Backdrop Video Control + Full Shelf Shortcut */}
          <div className="mt-7 flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={toggleBackdropVideo}
              aria-pressed={videoPlaying}
              className="inline-flex items-center gap-2 rounded-full border border-[#173f47]/12 bg-white/85 px-3.5 py-2 text-xs font-extrabold text-[#173f47] shadow-sm backdrop-blur-md transition hover:border-[#173f47]/25 hover:bg-white"
            >
              <span
                className={`size-2 rounded-full ${
                  videoPlaying
                    ? "animate-pulse bg-[#ef6d4f]"
                    : "bg-[#173f47]/35"
                }`}
                aria-hidden="true"
              />
              {videoPlaying ? (
                <>
                  <PauseIcon className="size-4 text-[#173f47]" />
                  Pause cozy backdrop
                </>
              ) : (
                <>
                  <PlayIcon className="size-4 text-[#ef6d4f]" />
                  Play cozy backdrop
                </>
              )}
            </button>

            <Link
              href="/books"
              className="inline-flex items-center gap-1.5 rounded-full px-3 py-2 text-xs font-black uppercase tracking-[.12em] text-[#173f47]/80 transition hover:text-[#ef6d4f]"
            >
              Explore full bookshelf <ArrowIcon className="size-4" />
            </Link>
          </div>
        </div>

        {/* Right Column: Curated 3-Moment "Peek Inside the Book" Stage */}
        <div
          className="relative mx-auto w-full max-w-[760px]"
          role="region"
          aria-roledescription="storybook preview"
          aria-label={`Peek inside ${bookTitle}`}
          onMouseEnter={() => setCarouselPaused(true)}
          onMouseLeave={() => setCarouselPaused(false)}
          onFocusCapture={() => setCarouselPaused(true)}
          onBlurCapture={() => setCarouselPaused(false)}
          onKeyDown={(event) => {
            if (event.key === "ArrowLeft") {
              event.preventDefault();
              stepScene(-1);
            } else if (event.key === "ArrowRight") {
              event.preventDefault();
              stepScene(1);
            }
          }}
        >
          {/* Dynamic ambient glow matching active illustration */}
          <div
            className={`pointer-events-none absolute -inset-6 rounded-[64px] blur-3xl transition-colors duration-700 ${activeScene.haloClass}`}
            aria-hidden="true"
          />

          {/* Stacked open-book paper backing for tactile depth */}
          <div
            className="pointer-events-none absolute inset-0 translate-x-2.5 translate-y-2.5 rotate-[1.4deg] rounded-[42px] border border-[#173f47]/10 bg-[#fff5d8]/90 shadow-lg max-sm:hidden"
            aria-hidden="true"
          />

          {/* Floating Book Badge (Top-Left) */}
          <Link
            href={bookHref}
            className="group absolute -left-2 -top-5 z-20 flex items-center gap-3 rounded-[22px] border border-[#173f47]/10 bg-[#fffdf8]/96 p-2.5 pr-4 shadow-[0_16px_38px_rgba(23,63,71,.16)] backdrop-blur-md transition hover:-translate-y-0.5 sm:-left-5"
          >
            <div className="relative size-12 shrink-0 overflow-hidden rounded-2xl border border-[#173f47]/12 bg-[#dff5f2] shadow-sm">
              <Image
                src="/assets/hero/quilt-cover.png"
                alt={`${bookTitle} cover`}
                fill
                sizes="48px"
                className="object-cover transition duration-300 group-hover:scale-105"
              />
            </div>
            <div>
              <p className="text-[10px] font-black uppercase tracking-[.15em] text-[#ef6d4f]">
                Peek Inside the Story
              </p>
              <p className="text-sm font-black tracking-[-.02em] text-[#173f47] group-hover:text-[#ef6d4f]">
                {bookTitle}
              </p>
              <p className="text-[11px] font-bold text-[#5e7478]">
                {bookAge} • {bookReadMinutes} min read
              </p>
            </div>
          </Link>

          {/* Main Open-Page Storybook Frame */}
          <div
            onPointerDown={(e) => {
              pointerStartX.current = e.clientX;
            }}
            onPointerUp={(e) => {
              if (pointerStartX.current === null) return;
              const delta = e.clientX - pointerStartX.current;
              pointerStartX.current = null;
              if (Math.abs(delta) > 40) {
                stepScene(delta < 0 ? 1 : -1);
              }
            }}
            className={`relative z-10 overflow-hidden rounded-[40px] border border-[#173f47]/12 bg-gradient-to-br ${activeScene.frameGradient} p-3 shadow-[0_30px_80px_rgba(23,63,71,.22)] transition-colors duration-700 sm:p-4`}
          >
            {/* Full Widescreen Illustration Canvas (Uncropped 16:9 Art!) */}
            <div className="relative aspect-[16/9.4] w-full overflow-hidden rounded-[28px] border border-[#173f47]/10 bg-[#dff5f2] shadow-inner">
              {CURATED_BOOK_SCENES.map((scene, idx) => {
                const isActive = idx === safeIndex;
                return (
                  <Image
                    key={scene.id}
                    src={scene.imageUrl}
                    alt={scene.imageAlt}
                    fill
                    priority={idx === 0}
                    sizes="(max-width: 1024px) 100vw, 740px"
                    className={`object-cover transition-all duration-700 ease-out ${
                      isActive
                        ? "z-10 scale-100 opacity-100"
                        : "z-0 scale-[1.03] opacity-0"
                    }`}
                  />
                );
              })}

              {/* Minimal airy corner pills — leaves 100% of character faces & artwork visible */}
              <div className="absolute right-3.5 top-3.5 z-20 flex items-center gap-2">
                <span className="rounded-full border border-[#173f47]/10 bg-[#fffdf8]/92 px-3.5 py-1 text-xs font-black text-[#173f47] shadow-sm backdrop-blur-sm">
                  {activeScene.pageBadge}
                </span>
                <span className="hidden rounded-full bg-[#173f47]/90 px-3.5 py-1 text-xs font-black text-[#ffd664] shadow-sm backdrop-blur-sm sm:inline-block">
                  Read + Watch
                </span>
              </div>
            </div>

            {/* Storybook Page Caption Card */}
            <div className="mt-3 rounded-[26px] border border-[#173f47]/10 bg-[#fffdf8]/96 p-4 shadow-[0_10px_28px_rgba(23,63,71,.08)] backdrop-blur-md sm:p-5">
              <div className="flex flex-col gap-3.5 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[11px] font-black uppercase tracking-[.15em] text-[#ef6d4f]">
                      {activeScene.title}
                    </span>
                    <span className="font-hand text-sm text-[#5e7478]">
                      — from {bookTitle}
                    </span>
                  </div>
                  <p className="mt-1.5 text-sm font-bold leading-relaxed text-[#173f47] sm:text-[15px]">
                    {activeScene.excerpt}
                  </p>
                </div>

                <div className="flex shrink-0 items-center gap-2">
                  <a
                    href={bookYoutubeHref}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex h-10 items-center gap-1.5 rounded-full border border-[#173f47]/15 bg-white px-3.5 text-xs font-black text-[#173f47] transition hover:-translate-y-0.5 hover:bg-[#eef8f6]"
                    title={`Watch "${bookTitle}" read-aloud on YouTube`}
                  >
                    <YouTubeIcon className="size-4 text-[#ef6d4f]" />
                    <span>Listen</span>
                  </a>
                  <Link
                    href={bookHref}
                    className="inline-flex h-10 items-center gap-1.5 rounded-full bg-[#ef6d4f] px-4 text-xs font-black text-white shadow-[0_4px_0_#c84f36] transition hover:-translate-y-0.5 active:translate-y-0.5"
                  >
                    <BookIcon className="size-4" />
                    <span>Open book</span>
                  </Link>
                </div>
              </div>
            </div>

            {/* 3 Curated Story Moments Strip (Replaces the 14-Book Slider!) */}
            <div
              className="mt-3 grid grid-cols-3 gap-2.5 sm:gap-3"
              role="tablist"
              aria-label="Selected moments from Room on the Quilt"
            >
              {CURATED_BOOK_SCENES.map((scene, idx) => {
                const isCurrent = idx === safeIndex;
                return (
                  <button
                    key={scene.id}
                    type="button"
                    role="tab"
                    aria-selected={isCurrent}
                    aria-label={`View ${scene.shortLabel} (${scene.pageBadge})`}
                    onClick={() => setActiveSceneIndex(idx)}
                    className={`group relative flex items-center gap-2.5 overflow-hidden rounded-[20px] border-2 p-2 text-left transition-all duration-300 ${
                      isCurrent
                        ? "border-[#173f47] bg-[#fffdf8] shadow-md ring-2 ring-[#ffd664]"
                        : "border-white/75 bg-white/70 opacity-85 hover:bg-white/95 hover:opacity-100"
                    }`}
                  >
                    <div className="relative aspect-[4/3] w-12 shrink-0 overflow-hidden rounded-xl border border-[#173f47]/10 bg-[#dff5f2] sm:w-16">
                      <Image
                        src={scene.imageUrl}
                        alt={scene.shortLabel}
                        fill
                        sizes="72px"
                        className="object-cover transition duration-300 group-hover:scale-105"
                      />
                    </div>

                    <div className="min-w-0 flex-1 pr-0.5">
                      <p className="text-[10px] font-black uppercase tracking-[.12em] text-[#ef6d4f]">
                        0{idx + 1}
                      </p>
                      <p className="truncate text-xs font-black text-[#173f47] sm:text-[13px]">
                        {scene.shortLabel}
                      </p>
                    </div>

                    {isCurrent && (
                      <span
                        className="absolute inset-x-0 bottom-0 h-1 bg-[#173f47]/10"
                        aria-hidden="true"
                      >
                        <span
                          key={`${scene.id}-${carouselPaused ? "paused" : "play"}`}
                          className={`block h-full bg-[#ef6d4f] ${
                            carouselPaused
                              ? "w-full"
                              : "animate-[sliderProgress_6.5s_linear_forwards]"
                          }`}
                        />
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
