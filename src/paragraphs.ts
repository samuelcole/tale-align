import type { Fragment } from "./types/Fragment.ts";

/**
 * A book's anchored paragraphs, in document order — the alignment targets. The
 * input is anchored HTML carrying `<p id="…">` (the anchor contract), so these
 * ids are exactly what a reader renders and deep links use. Rendering markdown
 * or any other source format to that anchored HTML is the caller's business —
 * this function reads `<p id>` tags, plus the `<section>` tags around them for
 * each paragraph's section name (see Fragment; TAL-625). Attributes after a
 * paragraph's id are ignored. One- and zero-word paragraphs
 * are dropped: the aligner needs words to lock onto, and they are not worth a
 * row.
 */
export function paragraphs(body: string): Fragment[] {
  const out: Fragment[] = [];
  let depth = 0;
  let section: string | undefined;
  for (const m of body.matchAll(
    /<section(?=[\s>/])([^>]*)>|<\/section\s*>|<p id="([^"]+)"(?:\s[^>]*)?>([\s\S]*?)<\/p>/g,
  )) {
    if (m[2] !== undefined) {
      const text = plain(m[3]);
      if (text.split(" ").length >= 2) {
        out.push(section === undefined ? [m[2], text] : [m[2], text, section]);
      }
    } else if (m[0].startsWith("</")) {
      depth = Math.max(0, depth - 1);
      if (depth === 0) {
        section = undefined;
      }
    } else if (!m[1].trimEnd().endsWith("/")) {
      // `<section … />` opens and closes at once and holds nothing.
      if (depth === 0) {
        section = sectionName(m[1]);
      }
      depth += 1;
    }
  }
  return out;
}

/** A section's name: the epub's own id a re-anchored body keeps as
 *  `data-name`, else its id; undefined when it has neither. */
function sectionName(attrs: string): string | undefined {
  const name = /(?:^|\s)data-name="([^"]*)"/.exec(attrs);
  const id = /(?:^|\s)id="([^"]*)"/.exec(attrs);
  return name?.[1] || id?.[1] || undefined;
}

function plain(html: string): string {
  return html
    .replace(/<[^>]+>/g, "")
    .replace(/&#(\d+);/g, (_, n) => String.fromCharCode(+n))
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&[a-z]+;/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}
