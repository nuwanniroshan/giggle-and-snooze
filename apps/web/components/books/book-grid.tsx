import { BookCard } from "@/components/books/book-card";
import { BookIcon } from "@/components/ui/icons";
import type { BookView } from "@/lib/books";

export function BookGrid({
  books,
  className = "mt-12",
}: {
  books: BookView[];
  className?: string;
}) {
  return (
    <div
      className={`grid gap-x-7 gap-y-12 sm:grid-cols-2 lg:grid-cols-4 ${className}`.trim()}
    >
      {books.map((book) => (
        <BookCard key={book.id} book={book} />
      ))}
    </div>
  );
}

export function EmptyShelf({
  title = "The bookshelf is being stocked.",
  description = "Fresh stories will appear here very soon.",
  showIcon = true,
  className = "mt-12",
}: {
  title?: string;
  description?: string;
  showIcon?: boolean;
  className?: string;
}) {
  return (
    <div
      className={`rounded-[34px] bg-[#eef8f6] px-6 py-14 text-center ${className}`.trim()}
    >
      {showIcon && <BookIcon className="mx-auto mb-4 size-10 text-[#173f47]" />}
      <h3 className="text-xl font-black text-[#173f47]">{title}</h3>
      <p className="mt-2 font-semibold text-[#61777b]">{description}</p>
    </div>
  );
}
