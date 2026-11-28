import type { BookView } from "@/lib/books";

const PAGE_SIZE = 612; // 8.5" x 8.5" square storybook at 72 pt/in

const UNICODE_TO_WINANSI: Record<number, number> = {
  0x2013: 0x96, // –
  0x2014: 0x97, // —
  0x2018: 0x91, // ‘
  0x2019: 0x92, // ’
  0x201c: 0x93, // “
  0x201d: 0x94, // ”
  0x2022: 0x95, // •
  0x2026: 0x85, // …
};

function sanitizePdfText(input: string): string {
  let out = "";
  for (let i = 0; i < input.length; i++) {
    const code = input.charCodeAt(i);
    const mapped = UNICODE_TO_WINANSI[code] ?? code;
    const byte = mapped <= 0xff ? mapped : 0x3f;
    const ch = String.fromCharCode(byte);
    if (ch === "\\" || ch === "(" || ch === ")") {
      out += `\\${ch}`;
    } else if (byte >= 32) {
      out += ch;
    }
  }
  return out;
}

function wrapLines(text: string, maxCharsPerLine: number): string[] {
  const paragraphs = text
    .replace(/\r\n/g, "\n")
    .split(/\n+/)
    .map((p) => p.trim())
    .filter(Boolean);

  const lines: string[] = [];
  for (let pIdx = 0; pIdx < paragraphs.length; pIdx++) {
    const words = paragraphs[pIdx].split(/\s+/);
    let current = "";
    for (const word of words) {
      const candidate = current ? `${current} ${word}` : word;
      if (candidate.length > maxCharsPerLine && current) {
        lines.push(current);
        current = word;
      } else {
        current = candidate;
      }
    }
    if (current) lines.push(current);
    if (pIdx < paragraphs.length - 1) {
      lines.push("");
    }
  }
  return lines;
}

function drawTextBlock(
  lines: string[],
  x: number,
  startY: number,
  fontKey: "F1" | "F2",
  fontSize: number,
  lineHeight: number,
  rgb: [number, number, number],
): string {
  const cmds: string[] = [
    "BT",
    `/${fontKey} ${fontSize} Tf`,
    `${rgb[0]} ${rgb[1]} ${rgb[2]} rg`,
  ];
  let y = startY;
  for (const line of lines) {
    if (line) {
      cmds.push(`1 0 0 1 ${x} ${y.toFixed(1)} Tm (${sanitizePdfText(line)}) Tj`);
    }
    y -= lineHeight;
  }
  cmds.push("ET");
  return cmds.join("\n");
}

function buildCoverStream(book: BookView): string {
  const titleLines = wrapLines(book.title, 22).slice(0, 3);
  const summaryLines = wrapLines(book.summary, 52).slice(0, 6);
  const subtitle = book.subtitle ? wrapLines(book.subtitle, 40).slice(0, 2) : [];

  const parts: string[] = [
    // Warm cream canvas
    `1 0.992 0.973 rg 0 0 ${PAGE_SIZE} ${PAGE_SIZE} re f`,
    // Mint header ribbon & soft sunshine accent card
    `0.875 0.961 0.949 rg 42 42 ${PAGE_SIZE - 84} ${PAGE_SIZE - 84} re f`,
    `1 0.992 0.973 rg 58 58 ${PAGE_SIZE - 116} ${PAGE_SIZE - 116} re f`,
    `0.937 0.427 0.31 RG 2 w 58 58 ${PAGE_SIZE - 116} ${PAGE_SIZE - 116} re S`,
    // Pill badge
    `1 0.839 0.392 rg 86 492 210 30 re f`,
    drawTextBlock(
      ["GIGGLE & SNOOZE STORYBOOK"],
      98,
      502,
      "F2",
      11,
      14,
      [0.09, 0.247, 0.278],
    ),
    drawTextBlock(titleLines, 86, 438, "F2", 32, 38, [0.09, 0.247, 0.278]),
  ];

  let cursorY = 438 - titleLines.length * 38 - 8;
  if (subtitle.length > 0) {
    parts.push(
      drawTextBlock(subtitle, 86, cursorY, "F1", 16, 22, [0.937, 0.427, 0.31]),
    );
    cursorY -= subtitle.length * 22 + 10;
  }

  parts.push(
    drawTextBlock(
      [`by ${book.author}  •  ${book.ageLabel}  •  ${book.readMinutes} min read`],
      86,
      cursorY,
      "F2",
      12,
      18,
      [0.369, 0.455, 0.471],
    ),
  );

  parts.push(
    drawTextBlock(
      summaryLines,
      86,
      cursorY - 38,
      "F1",
      13,
      20,
      [0.09, 0.247, 0.278],
    ),
  );

  if (book.dedication) {
    const dedLines = wrapLines(`“${book.dedication}”`, 54).slice(0, 2);
    parts.push(
      drawTextBlock(dedLines, 86, 118, "F1", 11, 16, [0.38, 0.46, 0.48]),
    );
  }

  parts.push(
    drawTextBlock(
      [`Watch read-alouds on YouTube: ${book.youtubeChannelUrl}`],
      86,
      80,
      "F2",
      10,
      14,
      [0.937, 0.427, 0.31],
    ),
  );

  return parts.join("\n");
}

function buildStoryPageStream(
  book: BookView,
  pageNumber: number,
  totalPages: number,
  heading: string | undefined,
  body: string,
): string {
  const bodyLines = wrapLines(body, 50).slice(0, 14);
  const parts: string[] = [
    `1 0.992 0.973 rg 0 0 ${PAGE_SIZE} ${PAGE_SIZE} re f`,
    `0.945 0.965 0.91 rg 48 48 ${PAGE_SIZE - 96} ${PAGE_SIZE - 96} re f`,
    `1 1 1 rg 66 86 ${PAGE_SIZE - 132} ${PAGE_SIZE - 168} re f`,
    drawTextBlock(
      [`${book.title.toUpperCase()}  •  PAGE ${pageNumber} OF ${totalPages}`],
      88,
      490,
      "F2",
      10,
      14,
      [0.937, 0.427, 0.31],
    ),
  ];

  let textStartY = 446;
  if (heading) {
    const headingLines = wrapLines(heading, 34).slice(0, 2);
    parts.push(
      drawTextBlock(
        headingLines,
        88,
        452,
        "F2",
        20,
        26,
        [0.09, 0.247, 0.278],
      ),
    );
    textStartY = 452 - headingLines.length * 26 - 16;
  }

  parts.push(
    drawTextBlock(
      bodyLines,
      88,
      textStartY,
      "F1",
      15,
      23,
      [0.09, 0.247, 0.278],
    ),
  );

  parts.push(
    drawTextBlock(
      [`Giggle & Snooze  •  Page ${pageNumber}`],
      88,
      64,
      "F2",
      10,
      14,
      [0.45, 0.52, 0.54],
    ),
  );

  return parts.join("\n");
}

export function generateStorybookPdf(book: BookView): Uint8Array {
  const storyPages =
    book.storyPreviewPages && book.storyPreviewPages.length > 0
      ? book.storyPreviewPages
      : [{ page: 1, title: book.title, text: book.summary }];

  const streams: string[] = [
    buildCoverStream(book),
    ...storyPages.map((p, idx) =>
      buildStoryPageStream(
        book,
        p.page ?? idx + 1,
        storyPages.length,
        p.title,
        p.text,
      ),
    ),
  ];

  // Object layout:
  // 1: Catalog
  // 2: Pages
  // 3: Font F1 (Helvetica)
  // 4: Font F2 (Helvetica-Bold)
  // For each page i (0..N-1):
  //   5 + i*2: Page object
  //   6 + i*2: Content stream object
  const objects: string[] = [];
  const pageObjIds: number[] = [];

  for (let i = 0; i < streams.length; i++) {
    pageObjIds.push(5 + i * 2);
  }

  objects.push("1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n");
  objects.push(
    `2 0 obj\n<< /Type /Pages /Kids [${pageObjIds.map((id) => `${id} 0 R`).join(" ")}] /Count ${pageObjIds.length} >>\nendobj\n`,
  );
  objects.push(
    "3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
  );
  objects.push(
    "4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n",
  );

  for (let i = 0; i < streams.length; i++) {
    const pageId = 5 + i * 2;
    const contentId = 6 + i * 2;
    const streamContent = streams[i];
    objects.push(
      `${pageId} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${PAGE_SIZE} ${PAGE_SIZE}] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents ${contentId} 0 R >>\nendobj\n`,
    );
    objects.push(
      `${contentId} 0 obj\n<< /Length ${streamContent.length} >>\nstream\n${streamContent}\nendstream\nendobj\n`,
    );
  }

  let pdf = "%PDF-1.4\n";
  const offsets: number[] = [0];
  for (const obj of objects) {
    offsets.push(pdf.length);
    pdf += obj;
  }

  const xrefOffset = pdf.length;
  pdf += `xref\n0 ${objects.length + 1}\n`;
  pdf += "0000000000 65535 f \n";
  for (let i = 1; i < offsets.length; i++) {
    pdf += `${String(offsets[i]).padStart(10, "0")} 00000 n \n`;
  }
  pdf += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xrefOffset}\n%%EOF\n`;

  const bytes = new Uint8Array(pdf.length);
  for (let i = 0; i < pdf.length; i++) {
    bytes[i] = pdf.charCodeAt(i) & 0xff;
  }
  return bytes;
}
