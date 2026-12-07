import { test } from "node:test";
import assert from "node:assert/strict";
import { paragraphs } from "../src/paragraphs.ts";

test("paragraphs() extracts [id, text] pairs in document order", () => {
  const body =
    '<p id="p-z">First paragraph here</p><p id="p-a">Second paragraph here</p>';
  assert.deepEqual(paragraphs(body), [
    ["p-z", "First paragraph here"],
    ["p-a", "Second paragraph here"],
  ]);
});

test("paragraphs() strips inner tags from the paragraph text", () => {
  const body = '<p id="p1">Hello <em>brave</em> <strong>new</strong> world</p>';
  assert.deepEqual(paragraphs(body), [["p1", "Hello brave new world"]]);
});

test("paragraphs() decodes numeric entities", () => {
  const body = '<p id="p1">It&#8217;s a test</p>';
  assert.deepEqual(paragraphs(body), [["p1", "It’s a test"]]);
});

test("paragraphs() decodes &amp; &lt; &gt;", () => {
  const body = '<p id="p1">Fish &amp; chips &lt;tag&gt; end</p>';
  assert.deepEqual(paragraphs(body), [["p1", "Fish & chips <tag> end"]]);
});

test("paragraphs() replaces other named entities with a space", () => {
  const body = '<p id="p1">before &nbsp; and &mdash; after words</p>';
  // &nbsp; and &mdash; both collapse to whitespace, then whitespace itself
  // collapses, so this reads as one space-separated run.
  assert.deepEqual(paragraphs(body), [["p1", "before and after words"]]);
});

test("paragraphs() collapses whitespace runs (including newlines) to a single space", () => {
  const body = '<p id="p1">  lots   of\n\n  whitespace   here  </p>';
  assert.deepEqual(paragraphs(body), [["p1", "lots of whitespace here"]]);
});

test("paragraphs() drops paragraphs with fewer than 2 words", () => {
  const body =
    '<p id="empty"></p><p id="one-word">Solo</p><p id="two-words">Two words</p>';
  assert.deepEqual(paragraphs(body), [["two-words", "Two words"]]);
});

test("paragraphs() ignores <p> tags without an id attribute", () => {
  const body = '<p>No id, two words</p><p id="p1">Has id two words</p>';
  assert.deepEqual(paragraphs(body), [["p1", "Has id two words"]]);
});

test("paragraphs() returns an empty array when there are no anchored paragraphs", () => {
  assert.deepEqual(paragraphs("<div>no paragraphs at all</div>"), []);
});

test("paragraphs() reads a paragraph that carries attributes after its id (TAL-474)", () => {
  // A re-anchored body keeps the epub's own id as data-name; the anchor is still id.
  const body =
    '<p id="01fr--fkelxn" data-name="id00002">Erstes Kapitel</p><p id="025m--jnriz8" class="x" data-name="id00003">In Front des Herrenhauses</p>';
  assert.deepEqual(paragraphs(body), [
    ["01fr--fkelxn", "Erstes Kapitel"],
    ["025m--jnriz8", "In Front des Herrenhauses"],
  ]);
});

test("paragraphs() names each paragraph's section, data-name first (TAL-625)", () => {
  // A re-anchored body (tale.fyi TAL-372): content-derived ids, the epub's
  // own section name kept as data-name. The name is what says "footnotes".
  const body =
    '<p id="loose">Outside any section</p>' +
    '<section id="a1--x" data-name="book-xxiv"><p id="b1--y">The last book.</p>' +
    '<section id="n1--z" data-name="inner"><p id="c1--w">Nested still counts outer.</p></section></section>' +
    '<section id="qlb8--tc9dl3" data-name="footnotes"><p id="f1--q">A note here.</p></section>' +
    '<section id="endnotes"><p id="endnotes-p1">Named by id alone.</p></section>' +
    '<section id="empty" data-name="colophon"/><p id="after">After a self-closed section</p>';
  assert.deepEqual(paragraphs(body), [
    ["loose", "Outside any section"],
    ["b1--y", "The last book.", "book-xxiv"],
    ["c1--w", "Nested still counts outer.", "book-xxiv"],
    ["f1--q", "A note here.", "footnotes"],
    ["endnotes-p1", "Named by id alone.", "endnotes"],
    ["after", "After a self-closed section"],
  ]);
});

test("paragraphs() opens a section only on a <section> tag, not a longer tag name", () => {
  const body =
    '<section-note id="x"><p id="a">Not in a section</p></section-note>' +
    '<section id="s"><p id="b">In section s</p></section>';
  assert.deepEqual(paragraphs(body), [
    ["a", "Not in a section"],
    ["b", "In section s", "s"],
  ]);
});
