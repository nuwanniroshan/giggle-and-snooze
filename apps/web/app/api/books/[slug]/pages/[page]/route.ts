import type { NextRequest } from "next/server";

import { resolveBookImageResponse } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export async function GET(
  _request: NextRequest,
  context: { params: Promise<{ slug: string; page: string }> },
) {
  const { slug, page } = await context.params;
  const pageNum = Number(page);
  if (!Number.isInteger(pageNum) || pageNum < 1 || pageNum > 200) {
    return Response.json({ error: "Invalid page number" }, { status: 400 });
  }
  return resolveBookImageResponse(slug, { page: pageNum });
}
