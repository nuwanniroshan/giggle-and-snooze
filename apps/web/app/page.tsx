import { HomeCatalogShell } from "@/components/home/home-catalog-shell";
import { HowItWorksSection } from "@/components/home/how-it-works-section";
import { MembershipSection } from "@/components/home/membership-section";
import { SiteFooter } from "@/components/layout/site-footer";
import { SiteHeader } from "@/components/layout/site-header";
import { getBooksCatalog } from "@/lib/server/books-repository";

export const dynamic = "force-dynamic";

export default async function HomePage() {
  const { books, source } = await getBooksCatalog();

  return (
    <main className="overflow-hidden bg-[#fffdf8]">
      <SiteHeader />
      <HomeCatalogShell initialBooks={books} initialSource={source} />
      <HowItWorksSection />
      <MembershipSection />
      <SiteFooter />
    </main>
  );
}
