import type { NextRequest } from "next/server";

import { isValidBookSlug, YOUTUBE_CHANNEL_URL } from "@/lib/books";
import { getBookBySlug } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export async function GET(
  _request: NextRequest,
  context: { params: Promise<{ slug: string }> },
) {
  const { slug } = await context.params;
  if (!isValidBookSlug(slug)) {
    return Response.json({ error: "Invalid book slug" }, { status: 400 });
  }

  const book = await getBookBySlug(slug);
  if (!book) {
    return Response.json({ error: "Book not found" }, { status: 404 });
  }

  return Response.json(
    {
      book,
      youtubeChannelUrl: YOUTUBE_CHANNEL_URL,
    },
    {
      headers: {
        "Cache-Control": "no-store",
      },
    },
  );
}
