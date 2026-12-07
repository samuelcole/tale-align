/** One alignment target: an anchored paragraph's id and its plain text. The id
 *  is the `<p id="…">` a reader deep links into, so it is also the key every
 *  timing the aligner emits comes back under.
 *
 *  The optional third element is the name of the top-level section the
 *  paragraph sits in: its `data-name` when it has one, else its id. It is how
 *  the worker tells apparatus (endnotes, footnotes, appendices) from narrative
 *  when the paragraph ids themselves are content-derived and say nothing
 *  (TAL-625). Absent outside any section. */
export type Fragment = [id: string, text: string, section?: string];
