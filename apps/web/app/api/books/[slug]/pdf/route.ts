import type { NextRequest } from "next/server";

import { resolveBookPdfResponse } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ slug: string }> },
) {
  const { slug } = await context.params;
  return resolveBookPdfResponse(slug, request);
}

export async function HEAD(
  request: NextRequest,
  context: { params: Promise<{ slug: string }> },
) {
  const { slug } = await context.params;
  const response = await resolveBookPdfResponse(slug, request);
  return new Response(null, {
    status: response.status,
    headers: response.headers,
  });
}
