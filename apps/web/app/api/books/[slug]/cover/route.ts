import type { NextRequest } from "next/server";

import { resolveBookImageResponse } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export async function GET(
  _request: NextRequest,
  context: { params: Promise<{ slug: string }> },
) {
  const { slug } = await context.params;
  return resolveBookImageResponse(slug, "cover");
}
