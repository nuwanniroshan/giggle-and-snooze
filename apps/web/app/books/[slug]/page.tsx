import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { BookPdfReader } from "@/components/books/book-pdf-reader";
import { getBookBySlug } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export async function generateMetadata({
  params,
}: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  const { slug } = await params;
  const book = await getBookBySlug(slug);
  if (!book) {
    return { title: "Story not found" };
  }
  return {
    title: book.title,
    description: book.summary,
  };
}

export default async function BookPage({
  params,
}: {
  params: Promise<{ slug: string }>;
}) {
  const { slug } = await params;
  const book = await getBookBySlug(slug);
  if (!book) notFound();

  return (
    <main className="h-dvh w-full overflow-hidden bg-[#12333a]">
      <BookPdfReader initialBook={book} />
    </main>
  );
}
