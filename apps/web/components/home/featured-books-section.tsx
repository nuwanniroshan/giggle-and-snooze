import Link from "next/link";

import { BookGrid, EmptyShelf } from "@/components/books/book-grid";
import { ArrowIcon, YouTubeIcon } from "@/components/ui/icons";
import { SectionHeading } from "@/components/ui/section-heading";
import {
  type BookView,
  YOUTUBE_CHANNEL_HANDLE,
  YOUTUBE_CHANNEL_URL,
} from "@/lib/books";

export function FeaturedBooksSection({ books }: { books: BookView[] }) {
  return (
    <section className="mx-auto max-w-[1440px] px-5 py-24 sm:px-8 lg:px-12">
      <div className="flex flex-col justify-between gap-6 sm:flex-row sm:items-end">
        <SectionHeading
          eyebrow="Fresh from the bookshelf"
          title="Stories kids ask for again"
          description="Click any storybook to open it in full screen, with gentle read-aloud episodes linked on YouTube."
        />
        <div className="flex flex-wrap items-center gap-5">
          <a
            href={YOUTUBE_CHANNEL_URL}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-2 rounded-full border border-[#173f47]/15 bg-white px-4 py-2.5 text-sm font-black text-[#173f47] transition hover:-translate-y-0.5 hover:bg-[#eef8f6]"
          >
            <YouTubeIcon className="size-4 text-[#ef6d4f]" />{" "}
            {YOUTUBE_CHANNEL_HANDLE}
          </a>
          <Link
            href="/books"
            className="inline-flex items-center gap-2 font-black text-[#173f47] transition hover:text-[#ef6d4f]"
          >
            See all {books.length > 0 ? `${books.length} ` : ""}stories{" "}
            <ArrowIcon className="size-5" />
          </Link>
        </div>
      </div>

      {books.length > 0 ? (
        <BookGrid books={books} />
      ) : (
        <EmptyShelf />
      )}
    </section>
  );
}
