import type { Metadata } from "next";

import { BooksExplorer } from "@/components/books/books-explorer";
import { SiteFooter } from "@/components/layout/site-footer";
import { SiteHeader } from "@/components/layout/site-header";
import { SectionHeading } from "@/components/ui/section-heading";
import { getBooksCatalog } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "Explore books",
};

export default async function BooksPage() {
  const { books, source } = await getBooksCatalog();

  return (
    <main className="flex min-h-screen flex-col bg-[#fffdf8]">
      <SiteHeader />
      <section className="mx-auto w-full max-w-[1440px] flex-1 px-5 py-16 sm:px-8 lg:px-12 lg:py-24">
        <SectionHeading
          as="h1"
          align="center"
          eyebrow="The story shelf"
          title="What shall we read today?"
          description="Browse joyful adventures, gentle bedtime tales, and curious little worlds. Click any storybook to start reading or watch along on YouTube."
          className="max-w-3xl"
        />
        <BooksExplorer books={books} initialSource={source} />
      </section>
      <SiteFooter />
    </main>
  );
}
