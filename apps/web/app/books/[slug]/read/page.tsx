import { redirect } from "next/navigation";

export default async function BookReadRedirectPage({
  params,
}: {
  params: Promise<{ slug: string }>;
}) {
  const { slug } = await params;
  redirect(`/books/${slug}`);
}
