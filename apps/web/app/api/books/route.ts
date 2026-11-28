import type { NextRequest } from "next/server";

import {
  AGE_FILTERS,
  type AgeFilter,
  type BooksCatalogResponse,
  matchesAgeFilter,
  YOUTUBE_CHANNEL_URL,
} from "@/lib/books";
import { getBooksCatalog } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const { searchParams } = request.nextUrl;
  const query = (searchParams.get("q") || "").trim().toLowerCase();
  const rawAge = (searchParams.get("age") || "").trim();
  const limitRaw = Number(searchParams.get("limit") || "0");

  const { books, source } = await getBooksCatalog();

  let normalizedAgeFilter: AgeFilter = "All ages";
  if (rawAge) {
    const withEnDash = rawAge.replace("-", "–") as AgeFilter;
    if ((AGE_FILTERS as readonly string[]).includes(withEnDash)) {
      normalizedAgeFilter = withEnDash;
    }
  }

  let filtered = books.filter((book) => {
    const matchesText =
      !query ||
      `${book.title} ${book.subtitle ?? ""} ${book.author} ${book.summary}`
        .toLowerCase()
        .includes(query);
    const matchesAge = matchesAgeFilter(book, normalizedAgeFilter);
    return matchesText && matchesAge;
  });

  if (Number.isInteger(limitRaw) && limitRaw > 0) {
    filtered = filtered.slice(0, limitRaw);
  }

  const payload: BooksCatalogResponse = {
    books: filtered,
    total: filtered.length,
    source,
    youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
  };

  return Response.json(payload, {
    headers: {
      "Cache-Control": "no-store",
    },
  });
}
