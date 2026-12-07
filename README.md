# tale-align

Align a public-domain audiobook to its text, word by word — and refuse to
ship the alignment unless it's trustworthy. Import a book from Project
Gutenberg and a recording from LibriVox, force-align them, and export a
standard **EPUB 3 with Media Overlays** that reads along in Thorium, Calibre,
and any other reader that honors overlays on reflowable books. (Apple Books
opens the epub but only engages read-aloud on fixed-layout books — a
platform limitation, not a property of the file.)

Extracted from — and dogfooded by — [tale.fyi](https://tale.fyi), where the
same pipeline drives the read-along player across hundreds of LibriVox
books.

> **Status: prototype.** The pipeline runs end to end; the edges are sharp.

## The stance: abstain rather than lie

Most text↔audio alignment tools transcribe the audio (Whisper), fuzzy-match
the transcript against the book, and always emit *something* — sometimes
subtly wrong. tale-align instead **forced-aligns** the text directly against
the audio's acoustics with a CTC model (wav2vec2 by default; Meta's `MMS_FA`
as an opt-in — see Licensing): one model, one error source, word timing
straight off the acoustic frames. The cost of that
choice is honesty about failure — a narrated edition that drifts from the
text, a recording whose opening never locks — so every alignment is judged
by five quality gates before it ships:

| gate              | bar    | catches                                                                                                   |
| ----------------- | ------ | --------------------------------------------------------------------------------------------------------- |
| median confidence | ≥ 0.8  | a genuinely wrong alignment                                                                               |
| span coverage     | ≥ 0.9  | holes between the first and last placed paragraph                                                         |
| document coverage | ≥ 0.5  | the "confidently wrong" partial lock                                                                      |
| lead              | ≤ 125s | a broken opening (whole unplaced leading sections — a cast list, a reader's intro — are discounted first) |
| tail              | ≤ 120s | a broken ending                                                                                           |

Where the narration starts and stops is measured against the narrative alone.
Apparatus a narrator legitimately skips (endnotes, footnotes, appendices,
prefaces, cast lists) is left out. It is recognised by name: a paragraph id
prefix (`endnotes-p12`), or since 0.7.0 the name of the top-level section the
paragraph sits in (its `data-name`, else its id). The section name is what
lets a body with content-derived paragraph ids still say "footnotes".
`paragraphs()` carries it as each fragment's optional third element.

A refusal is a first-class result: the verdict (and the bar it missed, in a
sentence) is recorded in the interchange document, and `export` will not
build an epub from a refused alignment. Better no read-along than one that
highlights the wrong paragraph.

## Three swappable stages

```
1 · acquire   any ebook source ──▶ book.epub          any audiobook source ──▶ audio/*.mp3
              (fetch-text: Gutenberg · fetch-audio: LibriVox · prepare: local files)
2 · align     book.epub + audio/ ──▶ book.html (anchored) + tale-align.json (times + verdict)
3 · deliver   tale-align.json ──▶ an EPUB 3 with Media Overlays (export, included)
                              ──▶ or your own consumer (a site's database loader, a player, …)
```

The seams are the design. Stage 1 emits **only standard formats** — an epub
and ordered MP3s — so a source adapter needs zero knowledge of this
pipeline: Gutenberg and LibriVox adapters are included, and Standard
Ebooks, unglue.it, or your own shelf are a small fetch script away
(`prepare` covers local files, including plain `.txt`). Stage 2 owns the
anchoring — the `<p id>` scheme the JSON is keyed on is the alignment's
contract with everything downstream — and text that already carries anchors
passes through untouched (that's how tale.fyi feeds its own stored books
through the library). Stage 3 is whatever consumes the interchange
document; the overlay epub exporter is the included sample, and tale.fyi
plugs its database loader in at the same seam.

Every stage speaks through one versioned JSON document — see
[FORMAT.md](FORMAT.md). The alignment itself is phrase- and word-level; the
epub is cut at paragraphs today, and a finer cut is a re-derive from the
stored words, never a re-align.

Everything the library hands back — a loaded document, an aligner's sync
map, a recording, an anchored book — comes back deep-frozen (`deepFreeze` is
exported for your own values). Build the next value from one instead of
editing it: `saveDoc(dir, { ...doc, audio })`, never `doc.audio = …`. Under
ESM's strict mode the second throws, which is the point — a result you
edited was never the result anything else saw.

**Imports.** Every export is on the package root, and every module is also its
own subpath — one file per export, named for it, so `tale-align/gate` is the
gates and nothing else (no `node:child_process` pulled into your bundle):

```ts
import { judge } from "tale-align/gate";
import type { Doc } from "tale-align/types/Doc";
```

## Quickstart

Requirements: Node ≥ 22.18, Python 3.11 or 3.12, [`uv`](https://docs.astral.sh/uv/),
`ffmpeg` on PATH.

```sh
pnpm install && pnpm build

# the aligner's own venv, installed from uv.lock — exact versions, hashes and
# all (torch ~2GB; model weights auto-download on first run). Without uv, the
# same lock in pip's shape:
#   python3.12 -m venv .venv
#   .venv/bin/pip install --require-hashes -r requirements.lock
uv sync

node dist/cli.js fetch-text  --gutenberg 41  --dir work/sleepy-hollow
node dist/cli.js fetch-audio --librivox 428  --dir work/sleepy-hollow
node dist/cli.js align       --dir work/sleepy-hollow --python .venv/bin/python
node dist/cli.js export      --dir work/sleepy-hollow --out sleepy-hollow.epub
```

On Apple Silicon the forward pass runs on the Metal GPU at full precision (~70× realtime,
auto-detected); CPU aligns at ~20×.

## Configuration

Operational knobs live in `tale-align/config`, read from the environment
once at load (the gates are deliberately not configuration — see
`src/gate.ts`):

| variable                 | default                            | what                                                                                                                 |
| ------------------------ | ---------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `ALIGN_PYTHON`           | `python3`                          | the aligner venv's interpreter                                                                                       |
| `TALE_ALIGN_STREAM_SECS` | `54000`                            | audio length above which the worker streams its emission to disk instead of RAM — tune to your memory                |
| `TALE_ALIGN_UA`          | `tale-align/<version> (+repo url)` | the user-agent on every fetch against gutenberg.org / librivox.org / archive.org — put your own name on your traffic |

## How the aligner works

Two global phases, no per-section state to lose (the worker's docstring in
[`src/align_worker.py`](src/align_worker.py) is the full story): a
whole-book CTC forward pass builds a monotone chain of word→frame anchors —
un-narrated text (a preface, a translator's note) simply fails to lock and
is skipped — then a bounded fine-align inside each anchor bracket recovers
every word's begin time. Because the chain strides from the first word, a
text that opens on unread front matter takes its first lock a stride into the
story; a lead-in walks that lock back paragraph by paragraph to where the
reading actually starts, so the opening paragraphs have times too. Books too long to hold in RAM stream their
emission to disk automatically.

## Reproducing an alignment

A verdict is a fact about a book *and* about the stack that judged it, so two
things have to hold still.

**The environment is locked.** `requirements.txt` is the readable spec;
`uv.lock` is what installs, and `requirements.lock` is that same lock exported
in pip's shape. Both pin every artifact, direct and transitive, to a version
and a sha256 — for both platforms this runs on: macOS arm64 (PyPI's wheels,
the MPS build) and Linux x86_64 (PyTorch's CPU index and its `+cpu` wheels,
because the default Linux wheel drags the CUDA runtime into machines that have
no GPU). Python 3.11 and 3.12 are both covered. Edit the pins in
`pyproject.toml`, run `pnpm py:lock`, commit the diff; CI fails if the lock or
the export has drifted from the spec.

`uv sync` needs no flags — which index a package comes from is routed per
package in `pyproject.toml`. A flat requirements file can't carry that routing,
so installing `requirements.lock` with pip on **Linux** means naming the CPU
index yourself, and only there:

```sh
pip install --require-hashes \
  --index-url https://download.pytorch.org/whl/cpu \
  --extra-index-url https://pypi.org/simple \
  -r requirements.lock
```

**A torch or torchaudio bump is a model change.** torchaudio is not an
ordinary dependency: the worker loads a `torchaudio.pipelines` constant whose
weights URL is baked into the installed release, so which torchaudio is
installed decides which checkpoint judges the book — and torch's CTC kernels
and MPS backend decide the numbers that come back from it. Treat the bump the
way you'd treat swapping the model: re-judge the books you care about, or at
minimum expect verdicts to move. What the lock buys is that this can only ever
happen as a commit somebody made, never as a side effect of when an
environment happened to be created.

**Every run says what judged it.** The worker reports its own stack in the
document's `meta`: `tale_align` (the release), `worker_sha` (the worker file's
own bytes, which catches a hand-copy that a version number can't), `model`,
`device`, and the installed `torch` and `torchaudio` versions. Locking makes
the environment stable; the fingerprint makes a stored verdict legible about
which stack produced it. Neither substitutes for the other — a lock still
changes when someone bumps it.

The pair locked here — torch 2.14.0 / torchaudio 2.11.0 — is the one the
current shipped alignments were produced on.

## Languages

The book's own `dc:language` reaches the aligner (`align --language <tag>`
overrides an epub whose metadata lies), and it decides how words are
normalized for the model's romanized dictionary. English strips to `[a-z']`.
Every other language **folds** its accents into that alphabet first — `é`→`e`,
`ç`→`c`, `œ`→`oe`, `æ`→`ae`, `’`→`'` — because deleting them instead mangles
the word the model is listening for (`être`→`tre`) and erases outright any
word made only of accented letters, which in French includes `à`. The phrase
cut's abbreviation guard is keyed the same way: French knows `Mme.` and
`Mlle.`; a language with no set of its own borrows English's.

English is left exactly as it was, deletion and all. A stored alignment is
read back by re-tokenizing the same text in the consumer's own runtime, so
changing that rule under an already-aligned book would move its highlights
with no re-align to put them back. The rule in force rides along in the
document (`alignment.language`; see [FORMAT.md](FORMAT.md)) so a consumer
knows which one to apply.

Non-English wants `--model mms_fa`: the default backend is English-only, and
the worker says so on stderr rather than quietly aligning French against an
English label set. See Licensing for what that opt-in costs.

## Licensing

The **code** is MIT, and so is the **default pipeline end to end**: the
default acoustic backend is `WAV2VEC2_ASR_BASE_960H` (MIT,
English-only, ~360MB), so out of the box nothing in tale-align restricts
commercial use.

No model weights ship in this repo. Each backend auto-downloads from
torchaudio's own hosting on first use:

| backend                     | license          | scope                                                     | weights |
| --------------------------- | ---------------- | --------------------------------------------------------- | ------- |
| `wav2vec2` (default)        | MIT              | English                                                   | ~360MB  |
| `mms_fa` (`--model mms_fa`) | **CC-BY-NC 4.0** | 1,100+ languages, trained for alignment, usually stronger | ~1.2GB  |

Choosing `--model mms_fa` is choosing Meta's non-commercial license — a
deliberate, per-run opt-in, never a default you inherit. Be honest with
yourself about the tradeoff: the default abstains noticeably more often. In
our testing, one recording that MMS_FA ships at median 0.96 with every
paragraph placed collapses below the gate on wav2vec2. That is the system
working — the gates judge each result on its own merits, and a book the
weaker model can't align confidently gates to text-only instead of shipping
wrong highlights — but if your pipeline is non-commercial, `--model mms_fa`
will rescue books the default refuses.

Texts from Project Gutenberg are imported with all Project Gutenberg
trademarks and boilerplate stripped, as their license requires of
redistributed plain public-domain text. LibriVox recordings are public
domain; the exported epub credits the narrators (`marc:relators` "nrt") and
carries both sources in `dc:source`.

## Colophon

Code mechanically written by Claude (Anthropic), largely as parallel
agents working against specified interface contracts; architected and
steered by [Samuel Cole](https://www.samuelcole.name/). Extracted from
[tale.fyi](https://tale.fyi)'s production read-along pipeline, whose
shipped alignments it reproduces.
