"use client";

import { FeaturedBooksSection } from "@/components/home/featured-books-section";
import { HeroSection } from "@/components/home/hero-section";
import { TrustStrip } from "@/components/home/trust-strip";
import type { BookSource, BookView } from "@/lib/books";
import { useBooksCatalog } from "@/lib/use-books-api";

export function HomeCatalogShell({
  initialBooks,
  initialSource,
}: {
  initialBooks: BookView[];
  initialSource: BookSource;
}) {
  const { books } = useBooksCatalog(initialBooks, initialSource);

  return (
    <>
      <HeroSection books={books} featured={books[0]} />
      <TrustStrip />
      <FeaturedBooksSection books={books} />
    </>
  );
}
