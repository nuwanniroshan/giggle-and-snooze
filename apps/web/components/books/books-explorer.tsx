"use client";

import { useMemo, useState } from "react";

import { BookGrid, EmptyShelf } from "@/components/books/book-grid";
import { SearchIcon, YouTubeIcon } from "@/components/ui/icons";
import {
  AGE_FILTERS,
  type AgeFilter,
  type BookSource,
  type BookView,
  matchesAgeFilter,
  YOUTUBE_CHANNEL_HANDLE,
  YOUTUBE_CHANNEL_URL,
} from "@/lib/books";
import { useBooksCatalog } from "@/lib/use-books-api";

export function BooksExplorer({
  books: initialBooks,
  initialSource = "catalog",
}: {
  books: BookView[];
  initialSource?: BookSource;
}) {
  const { books } = useBooksCatalog(initialBooks, initialSource);
  const [query, setQuery] = useState("");
  const [age, setAge] = useState<AgeFilter>("All ages");

  const filtered = useMemo(
    () =>
      books.filter((book) => {
        const matchesQuery =
          `${book.title} ${book.subtitle ?? ""} ${book.author} ${book.summary}`
            .toLowerCase()
            .includes(query.trim().toLowerCase());
        return matchesQuery && matchesAgeFilter(book, age);
      }),
    [age, books, query],
  );

  return (
    <>
      <div className="mx-auto mt-10 flex max-w-4xl flex-col gap-4 rounded-[28px] border border-[#173f47]/10 bg-white p-3 shadow-[0_15px_50px_rgba(23,63,71,.08)] sm:flex-row">
        <label className="flex flex-1 items-center gap-3 rounded-[20px] bg-[#f5f6ee] px-5">
          <SearchIcon className="size-5 shrink-0 text-[#173f47]" />
          <span className="sr-only">Search by title, author, or theme</span>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            className="h-14 w-full bg-transparent text-base font-semibold text-[#173f47] outline-none placeholder:text-[#829194]"
            placeholder="Search by title, author or theme…"
          />
        </label>

        <div
          className="flex gap-2 overflow-x-auto p-1"
          role="group"
          aria-label="Filter by age group"
        >
          {AGE_FILTERS.map((filter) => {
            const active = age === filter;
            return (
              <button
                key={filter}
                type="button"
                onClick={() => setAge(filter)}
                aria-pressed={active}
                className={`shrink-0 rounded-full px-4 py-3 text-sm font-black transition ${
                  active
                    ? "bg-[#173f47] text-white"
                    : "bg-white text-[#61777b] hover:bg-[#e9f8f6]"
                }`}
              >
                {filter}
              </button>
            );
          })}
        </div>
      </div>

      <div className="mx-auto mt-5 flex max-w-4xl flex-wrap items-center justify-between gap-3 px-2 text-sm font-bold text-[#61777b]">
        <span>
          Showing {filtered.length} {filtered.length === 1 ? "story" : "stories"}{" "}
          • Click any book to start reading
        </span>
        <a
          href={YOUTUBE_CHANNEL_URL}
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1.5 font-black text-[#173f47] transition hover:text-[#ef6d4f]"
        >
          <YouTubeIcon className="size-4 text-[#ef6d4f]" /> Watch read-alouds on{" "}
          {YOUTUBE_CHANNEL_HANDLE}
        </a>
      </div>

      {filtered.length > 0 ? (
        <BookGrid books={filtered} className="mt-10" />
      ) : (
        <EmptyShelf
          title="No stories found just yet."
          description="Try another title or age group."
          showIcon={false}
          className="mt-14"
        />
      )}
    </>
  );
}
