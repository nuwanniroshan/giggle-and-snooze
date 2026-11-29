"use client";

import { ButtonLink } from "@/components/ui/button";
import { ArrowIcon, BookIcon, YouTubeIcon } from "@/components/ui/icons";
import { type BookView, YOUTUBE_CHANNEL_URL } from "@/lib/books";

export function BookActions({ book }: { book: BookView }) {
  return (
    <div className="mt-9 flex flex-wrap gap-4">
      <ButtonLink href={`/books/${book.slug}`} variant="primary">
        <BookIcon className="size-5" /> Read Story{" "}
        <ArrowIcon className="size-5" />
      </ButtonLink>

      <ButtonLink
        href={book.youtubeUrl || YOUTUBE_CHANNEL_URL}
        variant="secondary"
        external
      >
        <YouTubeIcon className="size-5 text-[#ef6d4f]" /> Watch on YouTube
      </ButtonLink>
    </div>
  );
}
