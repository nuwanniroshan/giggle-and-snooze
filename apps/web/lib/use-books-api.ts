"use client";

import { useEffect, useState } from "react";

import type {
  BooksCatalogResponse,
  BookSource,
  BookView,
} from "@/lib/books";

export function useBooksCatalog(
  initialBooks: BookView[],
  initialSource: BookSource = "catalog",
) {
  const [books, setBooks] = useState<BookView[]>(initialBooks);
  const [source, setSource] = useState<BookSource>(initialSource);
  const [loading, setLoading] = useState(initialBooks.length === 0);

  useEffect(() => {
    let cancelled = false;

    async function refreshFromApi() {
      try {
        const res = await fetch("/api/books", { cache: "no-store" });
        if (!res.ok) return;
        const data = (await res.json()) as BooksCatalogResponse;
        if (!cancelled && Array.isArray(data.books)) {
          setBooks(data.books);
          setSource(data.source);
        }
      } catch {
        // Keep initial SSR books if offline
      } finally {
        if (!cancelled) setLoading(false);
      }
    }

    void refreshFromApi();
    return () => {
      cancelled = true;
    };
  }, []);

  return { books, source, loading };
}
