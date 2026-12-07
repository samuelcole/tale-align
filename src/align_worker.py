"""Forced-alignment worker — the per-book paragraph→audio-time aligner.

An audiobook and its text arrive with no timestamps between them, so this
worker generates the paragraph→time sync map. This is the compute core; the
tale-align CLI — or any other caller speaking the stdin/stdout JSON contract
below — feeds it a book and decides, from the confidence it returns, whether
the book ships read-along.

How it aligns (verified against the audio to ~10s, deep into a book — Dracula:
0.94 median confidence, 96% of paragraphs placed, spot-checked correct at
chapter 20+): a neural CTC forced aligner (torchaudio's MMS_FA) is accurate
inside a short window but drifts over a whole 37-minute section, and a book's
audio sections don't cleanly map to chapters (one section can hold several; a
chapter can straddle two; the reader skips epigraphs and announces "Chapter N"
mid-section). So we don't roll section-by-section. Instead, two global phases:

  * Phase 1 — anchor chain. Forward-pass the whole book once on the GPU (MPS
    when present, chunked so it stays fast and low-memory) into one emission.
    Then walk the text in fixed word-chunks; locate each chunk in the audio by a
    local search around its expected time, and a chunk that locks (sustained
    high score with a plausible speaking rate) becomes a monotone
    word→frame anchor. Un-narrated text (an epigraph, a heading, a mid-section
    announcement) simply fails to lock and is skipped — the next chunk
    self-corrects because it searches the same expected time. No per-section
    pointer to lose, so no runaway desync.
  * Lead-in — when the first lock is not on word 0, walk it back paragraph by
    paragraph over story text the chain stepped past, stopping at the first
    paragraph that does not lock (front matter nobody reads). See LEAD_IN_REF.
  * Phase 2 — fine-align. Inside each pair of bracketing anchors the span is
    short, so a bounded forced-align can't drift; each paragraph's BEGIN is its
    first word's begin frame (read-along needs the start; the next paragraph
    bounds it).

A book still ships only when its *median* paragraph confidence clears the
orchestrator's gate: a genuinely mis-aligned book (a narrated edition that drifts
from our text) reads low-median and stays honestly text-only. Individual
low-confidence rows can still be correct (numbers, names, and headings score low
even when placed right) — trust the book's median, not a single row.

We align at the WORD level and emit two cuts of the same data: `phrases` — one
begin per phrase, what the reader highlights today — and `words` — every word's
begin, the granularity-agnostic archive the orchestrator parks in Blob so any
future product call (coarser, finer, word-karaoke) is a re-derive, never a
days-long re-align.

I/O — a JSON job on stdin, the sync map as JSON on stdout (logs go to stderr):
  in:  {"frags": [["chapter-1-p1", "text of the paragraph"], ...],  # optional 3rd: section name
        "sections": ["/tmp/…/0001.mp3", "/tmp/…/0002.mp3", ...],  # playing order
        "language": "fr",  # optional; BCP-47 primary subtag, default "en"
        "model": "wav2vec2"}  # optional; "wav2vec2" (MIT, default) or "mms_fa" (CC-BY-NC)
  out: {"phrases": {"chapter-1-p1": [[phrase_index, begin, conf, section], ...], ...},
        "words":   {"chapter-1-p1": [[begin, "word", conf], ...], ...},
        "meta": {"paras": N, "placed": M, "phrases": P, "median_conf": C,
                 "inversions": I, "audio_s": S, "sections": K, "device": "mps"}}

Env: python 3.11 or 3.12, torch + torchaudio (model weights auto-download on
first use: wav2vec2 ~360MB, MMS_FA ~1.2GB), soundfile, numpy, and ffmpeg on
PATH. requirements.txt is the readable spec; uv.lock and requirements.lock are
the exact, hashed versions that install. A torchaudio bump moves the
checkpoint, so it is a model change rather than a dependency bump.
"""

import atexit
import hashlib
import json
import re
import os
import subprocess
import sys
import time
import unicodedata

import numpy as np
import soundfile as sf
import torch
import torchaudio

CH = 40 * 16000  # acoustic forward-pass chunk (40s) — fast, low-memory
# Phase-1 text step, in words — a ceiling now, not a constant. 45 words is
# ~20s of speech, the right stride for a book, and every confidence this
# aligner has ever recorded was measured at it. But it is also the *whole*
# document when the document is a 125-word blog post: three swings, and a
# single missed lock leaves phase 2 with one anchor and nothing to bracket,
# which reports as a 0.00 median — a refusal that reads like a bad recording.
# So the step follows the text, aiming for TARGET_ANCHORS locks, and stops
# shrinking at CHUNK_MIN, below which a chunk carries too little to be
# distinctive (probe() already wants max(8, n//2) words to land).
# The ceiling is what keeps books bit-for-bit: any text of 270 words or more
# resolves to 45 exactly as before.
CHUNK_MAX = 45
CHUNK_MIN = 12
TARGET_ANCHORS = 6
PROBE_S = 90  # phase-1 local-search probe window, in seconds
LOCK = 0.6  # phase-1 score to accept a chunk as an anchor
# How far before the expected-next mark a probe may start. The mark used to
# sit up to a minute past the narration (see probe()), so the search reached
# 25 s back to find what it had overshot. With the mark where the chunk ended,
# reaching back over audio already placed is how repetitive text ("thus saith
# the LORD of hosts", a refrain, a psalm's chorus) locks behind the chain. One
# probe stride of slack is all an accurate mark needs.
PROBE_BACK_S = 3
# A lost whole-book chain gets one stronger, bounded way back in: compare a
# forward window of text against the openings of the next few audio sections.
# Section boundaries are trustworthy time landmarks even when their titles do
# not map mechanically to ebook chapters. Requiring a higher score than an
# ordinary local lock keeps this recovery conservative.
RESYNC_LOCK = 0.75
RESYNC_SECTIONS = 4
RESYNC_TEXT_CHUNKS = 256
# How far below the best file a mid-book re-lock's earlier file may score and
# still win (see resync_at_section). Clean section openings measured 0.94 to
# 0.98 on Numbers; a lock just over RESYNC_LOCK against a clean one is not
# close, and a later clean file then wins as before (TAL-500).
RESYNC_MARGIN = 0.1
# When that fails mid-book, the audio may be what ran ahead: a dramatic
# reading's next file opens on its announcement and a cast list longer than
# the section probe's window (The Master Builder's Act II: ~195 s before the
# first line). Skipping text cannot catch up with that, since each lost streak
# moved 315 words for 20 s of audio. So first hold the text at the last good
# anchor and step the audio ahead, REWIND_S at a time, REWINDS times, before
# falling back to skipping text from where the streak left it (TAL-444).
REWIND_S = 60
REWINDS = 10
# Phase-2 window cap, in seconds of audio. A healthy inter-anchor gap is one
# CHUNK (~20s); when phase 1 skipped (unnarrated apparatus, a lost thread),
# the "gap" spans everything it skipped, and the aligner's trellis is
# frames × characters — so a sparse-anchor book OOM-kills the worker at ANY
# book size (the Tao Te Ching died at 1.6h of audio, 72 anchors over
# 38k words of mostly-unnarrated commentary). Text past an anchor's own
# locked chunk inside such a gap never locked in phase 1 and cannot honestly
# fine-align across minutes of unrelated audio; capping loses nothing that
# was ever placeable. 300s bounds the worst trellis near ~1 GB.
MAX_GAP_S = 300
# The opening, walked backward (TAL-407). Phase 1 strides from word 0, so a
# book that opens on text nobody reads (a transcriber's note, an imprint, a
# title page) takes its first lock at the first stride boundary that falls
# inside the story, and phase 2 only fills *between* anchors: the story words
# ahead of that lock were never aligned, and the reader's first paragraph had
# no begin. Cenizas lost its first paragraph's first 63 words that way, and
# Pinocchio its first two paragraphs. The lead-in walks back from the first
# lock one paragraph at a time, and keeps going only while
# each step locks as firmly as phase 1 would and joins the lock it extends:
# LEAD_IN_REF of the already-locked words ride along in every probe and must
# land where they already are, and no two words may sit further apart than a
# narrator pauses. Detached words are the failure the pauses catch: a window
# that opens before the true start lets the aligner park a text's first words
# on any earlier speech that sounds like them, at no cost to the rest.
LEAD_IN_REF = 8
MAX_WORD_PAUSE_S = 3.0  # between two words of one paragraph
MAX_PARA_PAUSE_S = 6.0  # between a paragraph's last word and the next one's first

# Per-process scratch (PID-tagged so two workers never clobber each other's).
WAVPATH = f"/tmp/_ab_{os.getpid()}.wav"
EMPATH = f"/tmp/_emission_{os.getpid()}.f16"


@atexit.register
def _cleanup() -> None:
    """Drop the on-disk emission (up to ~0.5 GB for a giant) whenever we exit."""
    for p in (WAVPATH, EMPATH):
        try:
            os.remove(p)
        except OSError:
            pass

job = json.load(sys.stdin)
# Two acoustic backends. The default is the MIT-licensed English wav2vec2 —
# weights auto-download from torchaudio's own hosting on first use, so the
# out-of-the-box pipeline is commercially clean end to end. MMS_FA (Meta's
# multilingual aligner, CC-BY-NC 4.0, trained specifically for alignment and
# usually somewhat stronger) is an explicit opt-in. An unknown request must
# fail loudly rather than silently align with the wrong acoustic model.
MODEL = job.get("model", "wav2vec2")
if MODEL not in ("wav2vec2", "mms_fa"):
    print(
        f"unknown model backend {MODEL!r}; supported: wav2vec2, mms_fa",
        file=sys.stderr,
    )
    sys.exit(2)
# A frag is [id, text] or [id, text, section]: the third is the name of the
# top-level section it sits in, which is how apparatus is recognised when the
# ids themselves are content-derived (see APPARATUS_RE; TAL-625).
frags = [
    {"id": f[0], "text": f[1], "section": f[2] if len(f) > 2 else None}
    for f in job["frags"]
]
section_files = job["sections"]
# Giants (the orchestrator sets this for books too long to hold in RAM) stream
# the emission to a disk memmap; everything else keeps it resident, which is
# faster — a zero-copy slice per align vs a memmap read+cast. See build_emission.
STREAM = bool(job.get("stream"))
# The text the book is written in, as a BCP-47 primary subtag — it decides how
# words are normalized for the model's dictionary and which abbreviations don't
# end a phrase (see FOLD and _ABBR below). A region-tagged "fr-FR" is French;
# an absent or unreadable value is English, which is what every alignment
# produced before this field existed assumed.
LANGUAGE = str(job.get("language") or "en").lower().split("-")[0] or "en"
if MODEL == "wav2vec2" and LANGUAGE != "en":
    print(
        f"warning: language {LANGUAGE!r} on the English-only wav2vec2 backend — "
        'pass "model": "mms_fa" for a multilingual alignment',
        file=sys.stderr,
    )

# Both acoustic backends read a romanized lowercase a-z + apostrophe alphabet,
# so every word is normalized into it before the model sees it. HOW is a
# language decision, and the two answers are not interchangeable:
#
#   * English deletes anything outside [a-z']. Every sync map this worker has
#     ever produced was computed that way, and a stored map is read back by
#     re-tokenizing the same text in the consumer's own runtime (a browser, an
#     epub exporter) — so changing the rule under an English book moves its
#     highlights onto the wrong words with no re-align to fix them. English
#     therefore keeps the deletion, exactly.
#   * Everything else FOLDS to that alphabet first (é→e, ç→c, œ→oe, æ→ae,
#     ’→'). Deleting instead mangles the very word the model is listening for
#     ("être" → "tre") and erases outright any word that is nothing but
#     accented letters — in French that includes "à", one of the most frequent
#     words in the book.
FOLD = LANGUAGE != "en"
# The Latin letters Unicode's own decomposition cannot take apart: a ligature
# or a struck-through stem is one indivisible codepoint, so its romanization
# has to be spelled out. Everything else (é, ç, ü, ñ, …) decomposes to a base
# letter plus combining marks, which _fold drops wholesale.
_TRANSLIT = str.maketrans(
    {
        "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ß": "ss",
        "ø": "o", "Ø": "O", "ð": "d", "Ð": "D", "þ": "th", "Þ": "TH",
        "đ": "d", "Đ": "D", "ł": "l", "Ł": "L",
        # The typographic apostrophe is the apostrophe: French elision writes
        # l’esprit, and the aligner's dictionary holds "l'esprit".
        "’": "'", "ʼ": "'",
    }
)


def _fold(word: str) -> str:
    """Transliterate a word toward the models' romanized alphabet: spell out the
    indivisible letters, then decompose and drop every combining mark. Deliberately
    a *fold*, not a strip — the caller still deletes whatever survives outside
    [a-z']. Mirrored character-for-character by consumers that re-derive the word
    cut from text (tale.fyi's browser highlight); see FORMAT.md."""
    decomposed = unicodedata.normalize("NFKD", word.translate(_TRANSLIT))
    return "".join(c for c in decomposed if unicodedata.category(c)[0] != "M")


def normalize(word: str) -> str:
    """One rendered token → the aligner's word, or "" if nothing survives."""
    return re.sub(r"[^a-z']", "", (_fold(word) if FOLD else word).lower())


# Abbreviations that end in a period but don't end a phrase — so we don't split
# "Dr. Seward". A light guard; the word-level archive means an occasional odd
# split is re-derivable, never a re-align. The set is per-language because the
# titles are: French abbreviates Madame to "Mme." and Mademoiselle to "Mlle.",
# and a phrase break there cuts a name in half. A language we have no set for
# gets English's — the fold above is what actually matters to the acoustics,
# and an unlisted abbreviation costs one extra phrase boundary, not a wrong one.
_ABBR_EN = {"mr", "mrs", "ms", "dr", "st", "prof", "sr", "jr", "vs", "no", "mt"}
_ABBR_FR = {
    "m", "mm", "mme", "mmes", "mlle", "mlles", "me", "mgr",
    "dr", "drs", "st", "ste", "sts", "stes",
    "av", "apr", "cf", "chap", "vol", "no", "art", "fig", "ed", "env", "ibid",
}
_ABBR = _ABBR_FR if LANGUAGE == "fr" else _ABBR_EN
_MIN_PHRASE = 4  # merge shorter fragments into the previous one, so a comma in
# "red, white, and blue" doesn't spawn two-word highlights.


def phrases(text: str) -> list[str]:
    """Split a paragraph into phrases — the highlight unit (readbeyond-style,
    finer than a sentence so long sentences stay followable). Breaks on clause
    and sentence punctuation (. ? ! ; : , —), skips breaks after an abbreviation
    or single initial, and merges fragments below _MIN_PHRASE words forward."""
    out, buf = [], []
    toks = text.split()
    for k, tok in enumerate(toks):
        buf.append(tok)
        if tok[-1:] in ".?!;:,—" and k + 1 < len(toks):
            core = re.sub(r"[^a-z]", "", (_fold(tok) if FOLD else tok).lower())
            if tok[-1:] in ".?!;" and (core in _ABBR or len(core) <= 1):
                continue
            out.append(buf)
            buf = []
    if buf:
        out.append(buf)
    # merge short fragments into the previous phrase (or the next, for the first)
    merged: list[list[str]] = []
    for frag in out:
        if merged and len(frag) < _MIN_PHRASE:
            merged[-1].extend(frag)
        else:
            merged.append(frag)
    if len(merged) > 1 and len(merged[0]) < _MIN_PHRASE:
        first = merged.pop(0)
        merged[0][:0] = first  # prepend the short opener onto the next phrase
    return [" ".join(m) for m in merged] or [text]


# Flat word list; each word carries its paragraph index and its phrase index
# *within that paragraph*. The aligner works on words; we report paragraphs
# (phrase 0) and phrases (from these indices), and archive every word.
words: list[str] = []
wpar: list[int] = []
wphrase: list[int] = []
for i, fr in enumerate(frags):
    for j, phrase in enumerate(phrases(fr["text"])):
        for w in phrase.split():
            nw = normalize(w)
            if nw:
                words.append(nw)
                wpar.append(i)
                wphrase.append(j)
W = len(words)
# The step can only be chosen once the text is known; see CHUNK_MAX above.
CHUNK = max(CHUNK_MIN, min(CHUNK_MAX, W // TARGET_ANCHORS))

DEV = "mps" if torch.backends.mps.is_available() else "cpu"

def _self_fingerprint():
    """What this worker actually is, asked of the worker itself.

    A verdict is a function of the thing that produced it, and a caller that
    reports its own `package.json` is describing a sibling, not the process that
    ran. On 2026-09-14 a production alignment ran against a `dist/` hand-copied
    over the installed package: byte-identical to what shipped, but nothing in
    the version string could have said so either way.

    So report two things. The version answers "which release", and is read from
    the package this file is installed inside. The digest answers "which code",
    and is this file's own bytes — which is the half that catches a hand-copy,
    a local edit, or a patched install, none of which move a version number.
    """
    version = "unknown"
    try:
        manifest = os.path.join(os.path.dirname(__file__), "..", "package.json")
        with open(manifest, encoding="utf-8") as fh:
            version = json.load(fh).get("version") or "unknown"
    except Exception:
        pass
    try:
        with open(__file__, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()[:12]
    except Exception:
        digest = "unknown"
    return version, digest


VERSION, WORKER_SHA = _self_fingerprint()

# Paragraph ids of the parts of a book a narrator legitimately leaves unread.
# Standard Ebooks names its files by epub:type, and tale's importer keeps the
# file name as the section id, so the apparatus is legible from the id alone:
# `endnotes-p12`, `appendix-2-p4`, `preface-p1`, `dramatis-personae-p3`.
# The most unplaced leading audio the lead measure will discount as a cast
# list or a reader's introduction. Measured cast lists run 125-300 s.
MAX_DISCOUNT_S = 300.0

APPARATUS_RE = re.compile(
    r"^(endnote|endnotes|footnote|footnotes|appendix|appendices|glossary|"
    r"notes|note|translator-note|translators-note|translators-preface|"
    r"translator-preface|prefatory-note|editors-note|editor-note|preface|"
    r"introduction|foreword|afterword|dedication|epigraph|dramatis-personae|"
    r"bibliography|index|advertisement|colophon|loi|halftitle|halftitlepage|"
    r"titlepage|imprint|copyright)(-|$)"
)
# Full precision everywhere. Half precision on the GPU was ~1.7x faster and was
# believed to cost nothing, because the median confidence and every gate came out
# identical. They do — and the alignment underneath does not. Pinocchio (Gutenberg
# 52484 against LibriVox 547, MMS_FA), 2026-10-17, phrase starts against a CPU
# fp32 run: MPS fp16 moved 129 of 5,274 phrases by more than half a second, a
# stretch of chapter XXIV by about a minute at confidence 0.1-0.4 where fp32
# places it at 0.84-0.99; MPS fp32 matched the CPU on every phrase (max gap 0.0s).
# Same verdict all three ways, so no gate can catch it. A wrong highlight is the
# failure this tool exists to refuse; the minutes are cheaper.
HALF = False

# Both backends satisfy one contract the rest of the worker is written
# against: `tokenizer(words)` → per-word token-id lists, and
# `aligner(emission, tokens)` → per-word lists of spans carrying
# .start/.end/.score in frames. MMS_FA is a Wav2Vec2FABundle and ships both
# callables; WAV2VEC2_ASR_BASE_960H is an ASR bundle, so its two callables
# are built here from the model's own label set and torchaudio's
# forced_align. Everything downstream — chunked emission, the two phases,
# the gates — is backend-blind.
if MODEL == "mms_fa":
    bundle = torchaudio.pipelines.MMS_FA
    model = bundle.get_model().to(DEV)
    tokenizer = bundle.get_tokenizer()
    aligner = bundle.get_aligner()  # CTC align stays on CPU (tiny; no MPS kernel)
    STAR = bundle.get_dict()["*"]
else:
    bundle = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H
    model = bundle.get_model().to(DEV)
    _labels = bundle.get_labels()  # ('-', '|', 'E', 'T', …, "'"); blank is 0
    _dic = {c: i for i, c in enumerate(_labels)}
    _SEP = _dic["|"]
    # The wildcard, which the ASR labels lack: one more column, appended after
    # the log-softmax at log-probability 0 — exactly how torchaudio extends
    # MMS_FA's output for its own star token (see probe()).
    STAR = len(_labels)

    def tokenizer(ws):
        # Words arrive normalized to [a-z']; the ASR labels are uppercase.
        return [[_dic[c] for c in w.upper() if c in _dic] for w in ws]

    def aligner(emission, tokens):
        # The ASR model was trained emitting '|' at word boundaries, so the
        # targets carry separators — closer to its training distribution than
        # bare concatenation, and it sharpens word-begin frames.
        #
        # Those separators also mean the caller's frame budget (~1 frame per
        # character) undercounts by one per word, and CTC additionally needs
        # a blank frame between repeated letters ("ll"), so a sparse-anchor
        # gap that packs words right up to the window blows CTC's T ≥ L
        # invariant. Enforce feasibility here: keep only the words whose
        # full CTC cost fits the frames, exactly the trimming spirit of the
        # caller — a truncated tail never locked in phase 1 anyway.
        budget = emission.shape[0] - 8
        flat = [_SEP]
        cost = 1
        kept = 0
        for t in tokens:
            reps = sum(1 for a, b in zip(t, t[1:]) if a == b)
            word_cost = len(t) + 1 + reps
            if cost + word_cost > budget:
                break
            flat.extend(t)
            flat.append(_SEP)
            cost += word_cost
            kept += 1
        if kept == 0:
            return []
        tokens = tokens[:kept]
        log_probs = torch.log_softmax(emission.unsqueeze(0), dim=-1)
        if STAR in flat:
            log_probs = torch.cat(
                (log_probs, torch.zeros((*log_probs.shape[:2], 1))), dim=-1
            )
        targets = torch.tensor([flat], dtype=torch.int32)
        frames, scores = torchaudio.functional.forced_align(
            log_probs, targets, blank=0
        )
        # One merged span per target token, in target order; probabilities
        # (exp of log-probs) so scores land on the same 0..1 scale the MMS
        # aligner reports and the gates were calibrated on.
        spans = torchaudio.functional.merge_tokens(frames[0], scores[0].exp())
        out, k = [], 0
        for t in tokens:
            word_spans = []
            while k < len(spans) and len(word_spans) < len(t):
                if spans[k].token == _SEP:
                    k += 1
                    continue
                word_spans.append(spans[k])
                k += 1
            out.append(word_spans)
        return out


if HALF:
    model = model.half()


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _section_chunks():
    """Decode each section and yield its per-chunk MPS emissions [frames, tokens],
    plus a running total-samples count via the caller's list. One place for the
    ffmpeg/decode/forward-pass loop, so the RAM and streaming builders share it."""
    with torch.inference_mode():
        for path in section_files:
            # check=True so a decode failure raises instead of silently leaving a
            # stale wav behind — a corrupt emission would misalign the whole book.
            subprocess.run(
                ["ffmpeg", "-y", "-i", path, "-ar", "16000", "-ac", "1", WAVPATH],
                capture_output=True,
                check=True,
            )
            data, _ = sf.read(WAVPATH, dtype="float32")
            _section_chunks.samples += len(data)
            for s in range(0, len(data), CH):
                piece = data[s : s + CH]
                # The wav2vec2 feature convs need a real window; a tiny trailing
                # remainder (a few ms — sometimes a single sample) has no frames
                # to give and crashes the conv. Skipping it drops inaudible tail.
                if len(piece) < 640:
                    continue
                chunk = torch.from_numpy(piece).unsqueeze(0).to(DEV)
                if HALF:
                    chunk = chunk.half()
                em, _ = model(chunk)
                yield em[0], path


_section_chunks.samples = 0


def build_emission():
    """Forward-pass every section into the whole-book emission. In memory by
    default (a torch tensor — the aligner slices it zero-copy, which is the fast
    path for the ~99% of books that fit). For a giant (STREAM), write it to a
    float16 memmap on disk instead: phase 1 only ever reads a ~90s slice per lock,
    so a 50-hour, 9M-frame emission that would OOM if resident stays cheap. fp16
    loses nothing — the MPS pass is already fp16 and the aligner casts back.
    Returns (emission, ratio_secs_per_frame, section_frame_bounds, audio_secs)."""
    bounds = [0]
    prev = None  # so a section boundary lands after the section's last chunk
    if STREAM:
        frames = 0
        ntok = 0
        with open(EMPATH, "wb") as ef:
            for em, path in _section_chunks():
                if path != prev and prev is not None:
                    bounds.append(frames)
                prev = path
                arr = em.to(torch.float16).cpu().numpy()  # [frames, tokens]
                ntok = arr.shape[1]
                ef.write(arr.tobytes())
                frames += arr.shape[0]
        bounds.append(frames)
        emission = np.memmap(EMPATH, dtype=np.float16, mode="r", shape=(frames, ntok))
    else:
        ems = []
        for em, path in _section_chunks():
            if path != prev and prev is not None:
                bounds.append(sum(e.size(0) for e in ems))
            prev = path
            ems.append(em.float().cpu())  # aligner (CPU) wants float32
        bounds.append(sum(e.size(0) for e in ems))
        emission = torch.cat(ems, dim=0)
        frames = emission.size(0)
    total = _section_chunks.samples
    ratio = total / frames / 16000
    return emission, ratio, bounds, total / 16000


def align(emission, f0, f1, wi, we, star=False):
    """Forced-align words[wi:we] to emission[f0:f1]; return per-word
    (global_word_index, begin_frame, end_frame, score). Trims the word count so
    the CTC targets always fit the frame budget (~1 frame per character).
    `star` brackets the words with the wildcard token, which takes the window's
    speech before and after them (see probe())."""
    f0, f1 = max(0, int(f0)), min(emission.shape[0], int(f1))
    we = min(we, len(words))  # callers pass a little slack (w1 + 2); don't overrun
    if f1 - f0 < 120 or we <= wi:
        return []
    avail = f1 - f0
    tot, end = 0, wi
    while end < we and tot < avail - 40:
        tot += len(words[end]) + 1
        end += 1
    we = max(wi + 1, min(we, end))
    if we <= wi:
        return []
    region = emission[f0:f1]
    # RAM path: a zero-copy torch view. Streaming path: pull the window off the
    # memmap and cast fp16→fp32 for the CPU aligner.
    sl = (
        region
        if torch.is_tensor(region)
        else torch.from_numpy(np.asarray(region, dtype=np.float32))
    )
    tokens = tokenizer(words[wi:we])
    if star:
        tokens = [[STAR], *tokens, [STAR]]
    with torch.inference_mode():
        spans = aligner(sl, tokens)
    if star:
        # The leading wildcard always fits; the trailing one is the first
        # target a backend trims when the window runs short.
        spans = spans[1:-1] if len(spans) == len(tokens) else spans[1:]
    out = []
    for k, sp in enumerate(spans):
        score = sum(s.score * (s.end - s.start) for s in sp) / max(
            1, sum(s.end - s.start for s in sp)
        )
        out.append((wi + k, f0 + sp[0].start, f0 + sp[-1].end, score))
    return out


def probe(emission, ratio, f0, wi, n):
    """Score how well words[wi:wi+n] lock onto audio starting at frame f0.
    Combines mean word score with a speaking-rate plausibility check (a wrong
    lock crams or stretches the words to an implausible median gap).

    The chunk is bracketed by the wildcard token (TAL-444). Without it, every
    frame of the 90 s window had to belong to the chunk's own words, so CTC
    stretched them over the speech either side: the chunk's last words ran on
    across the narration that follows (in Malachi the first lock's words end
    near 26 s and its last word "ended" at 73 s), and phase 1 set its
    expected-next mark at that end. Later probes started past the narration
    they were looking for, chunks missed, the chain drifted or false-locked on
    repetitive text, and long books lost whole sections. The smear also
    inflated the median gap, so the plausibility check sank correct locks. The
    wildcard takes the window's other speech, and the words land where they
    are said."""
    fps = 1 / ratio
    aw = align(emission, f0, f0 + int(PROBE_S * fps), wi, min(W, wi + n), star=True)
    if len(aw) < max(8, n // 2):
        return 0.0, aw
    return lock_score(aw, ratio), aw


def lock_score(aw, ratio):
    """Mean word score, discounted when the median begin-to-begin gap is not a
    speaking rate — the phase-1 lock criterion, shared with the lead-in."""
    scores = [s for *_, s in aw]
    gaps = sorted((aw[k + 1][1] - aw[k][1]) * ratio for k in range(len(aw) - 1))
    medgap = gaps[len(gaps) // 2] if gaps else 0.3
    plaus = 1.0 if 0.12 <= medgap <= 0.6 else (0.5 if 0.08 <= medgap <= 0.9 else 0.15)
    return (sum(scores) / len(scores)) * plaus


def lead_in(emission, ratio, w0, ref):
    """Extend the first anchor backward over narrated text phase 1 stepped past.

    `w0` is the first anchor's word and `ref` the aligned words of the lock
    that placed it. Each step aligns the paragraph (or the part of it) that
    ends just before the current start, together with LEAD_IN_REF locked
    words after it, against audio that ends with those words; it is kept only
    when its own words score at phase 1's LOCK, the locked words stay put, and
    no pause between neighbouring words is longer than a narrator takes. The
    walk stops at the first step that fails — narration starts after the front
    matter, so the first paragraph nobody reads ends the opening.

    Returns the new anchors, earliest first, and the frame the walk placed `w0`
    at (the lock's own first word is its least constrained: Cenizas's opening
    lock put it 50s early, in the LibriVox announcement). Empty when the first
    step fails, and the first anchor then stands exactly as phase 1 left it.
    """
    fps = 1 / ratio
    w_first, f_first = w0, None
    found = []
    while w0 > 0:
        ws = w0 - 1
        while ws > 0 and wpar[ws - 1] == wpar[w0 - 1]:
            ws -= 1
        held = {g: bf for g, bf, _ef, _sc in ref if w0 <= g < w0 + LEAD_IN_REF}
        if len(held) < 3:
            break
        # The latest the step can start is the second-earliest locked word: the
        # earliest may be a detached one. It ends 2s past the last locked word.
        ceiling = sorted(held.values())[1]
        hi = max(ef for g, _bf, ef, _sc in ref if g in held) + int(2 * fps)
        # Room for the paragraph at a slow 0.8s a word, plus a margin, and never
        # more than phase 2's trellis cap (MAX_GAP_S).
        reach = int(min((w0 - ws) * 0.8 + 25, MAX_GAP_S) * fps)
        best = (-1.0, None)
        for ff in range(max(0, ceiling - reach), ceiling, int(3 * fps)):
            aw = align(emission, ff, hi, ws, w0 + LEAD_IN_REF)
            own = [x for x in aw if x[0] < w0]
            if len(own) < w0 - ws:
                continue
            if any(
                b[1] - a[1]
                > (MAX_WORD_PAUSE_S if wpar[a[0]] == wpar[b[0]] else MAX_PARA_PAUSE_S)
                * fps
                for a, b in zip(aw, aw[1:])
            ):
                continue
            drift = sorted(abs(bf - held[g]) for g, bf, _ef, _sc in aw if g in held)
            if len(drift) < len(held) or drift[len(drift) // 2] > 0.5 * fps:
                continue
            sc = lock_score(own, ratio)
            if sc > best[0]:
                best = (sc, aw)
        if best[0] < LOCK:
            break
        aw = best[1]
        if f_first is None:
            f_first = next(bf for g, bf, _ef, _sc in aw if g == w_first)
        found.append((ws, aw[0][1]))
        w0, ref = ws, aw
    return found[::-1], f_first


def resync_at_section(
    emission, ratio, bounds, text_start, time_start
) -> tuple[int, list] | None:
    """Find a strong monotone lock after the local phase-1 chain gets lost.

    The ordinary walk deliberately searches only near its expected time. That
    is fast and accurate while the chain is healthy, but a single long chapter
    or edition discontinuity can leave it unable to reach the next clean text:
    the old recovery advanced 315 ebook words for every 20 seconds of audio, so
    it could actually move farther from the diagonal.

    Audio-section starts are cheap, known landmarks. Probe the next few of them
    against a bounded text window beginning immediately after the last good
    anchor, then accept only a stronger-than-normal match. Both axes move
    forward, so the resulting anchor preserves the chain's monotonicity.
    """
    fps = 1 / ratio
    opening = text_start == 0 and time_start == 0
    # Include the zero-second boundary only when the chain has never locked.
    # Without it, an opening recovery can only begin at file 2 even when file 1
    # has a clean match after the LibriVox announcement. Later recovery keeps
    # its previous boundary set and strongest-match behavior.
    candidates = bounds[:-1] if opening else bounds[1:-1]
    section_starts = [
        b
        for b in candidates
        if b >= time_start - int(PROBE_S * fps)
    ][:RESYNC_SECTIONS]
    text_end = min(W - 5, text_start + RESYNC_TEXT_CHUNKS * CHUNK)

    # Prefer the earliest audio boundary with a strong lock: a slightly
    # stronger later file otherwise eclipses valid earlier ones and the walk
    # skips every file in between. At the opening, Worst Journey's file 3
    # eclipsed files 1 and 2 (a 51-minute lead), so the first file clearing
    # the bar wins outright. Mid-book, Numbers lost the thread in chapter 1's
    # census and file 5 (0.98) eclipsed file 2 (0.94), skipping chapters 3 to
    # 8 (TAL-500). There the text window spans thousands of words and can
    # hold repeated passages, so an earlier file must also come within
    # RESYNC_MARGIN of the best: a coincidental lock just over the bar still
    # loses to a clean one later. Both axes stay monotone either way.
    found = []  # (score, word index, aligned words), in audio order
    for section_start in section_starts:
        best = (-1.0, None, None)  # (score, word index, aligned words)
        # Begin just before the file boundary so a clipped word or a tiny
        # decoder/frame discrepancy cannot hide an otherwise clean opening.
        frame_start = max(time_start, section_start - int(3 * fps))
        for candidate in range(text_start, text_end, CHUNK):
            sc, aw = probe(emission, ratio, frame_start, candidate, CHUNK)
            if sc > best[0]:
                best = (sc, candidate, aw)
        score, candidate, aw = best
        if score >= RESYNC_LOCK and candidate is not None and aw:
            if opening:
                return candidate, aw
            found.append(best)
    if not found:
        return None
    log(
        "  phase 1: re-lock candidates "
        + ", ".join(f"word {c} {s:.3f}" for s, c, _ in found)
    )
    top = max(s for s, _, _ in found)
    _, candidate, aw = next(f for f in found if f[0] >= top - RESYNC_MARGIN)
    return candidate, aw


def main():
    t0 = time.time()
    emission, ratio, bounds, audio_s = build_emission()
    t_emit = time.time()
    F = emission.shape[0]
    fps = 1 / ratio
    log(
        f"  emission {tuple(emission.shape)} for {audio_s:.0f}s audio on {DEV} "
        f"in {t_emit - t0:.0f}s ({'stream' if STREAM else 'ram'})"
    )

    # -------- Phase 1: build the monotone anchor chain --------
    anchors: list[tuple[int, int]] = []  # (word_index, precise begin frame)
    wi, t, skips = 0, 0, 0
    last_good_wi, last_good_t = 0, 0
    lost, rewinds, frontier = False, 0, None  # see REWIND_S
    first_lock = None  # the aligned words of the chain's first anchor
    # A candidate needs enough audio after it to be worth probing — 30s for a
    # book, but never more than a third of a short recording. The fixed 30s
    # forbade the last half-minute of any file from hosting an anchor, which is
    # invisible at book scale and fatal at post scale: lock the opening of a
    # 53s recording, land the expected-next mark near its end, and every
    # remaining candidate falls in the forbidden tail — the loop then runs to
    # completion without probing even once, leaving one anchor and a 0.00
    # median. Audio of 90s or more is unaffected (a third of it exceeds 30s).
    #
    # And never more than the chunk itself needs (TAL-444). The book's last
    # chunk starts within seconds of the end of the narration, so a fixed
    # floor skipped every one of its candidates and the ending never got an
    # anchor: Haggai's closing paragraph went unplaced with 27 s of audio
    # left. A chunk needs at least its words at the fastest plausible pace
    # (lock_score()'s 0.12 s floor); align() trims any that do not fit, and
    # probe() refuses a chunk left too short to judge.
    tail_room = min(int(30 * fps), F // 3)
    while wi < W - 5:
        best = (-1.0, None)  # (score, aligned_words)
        room = min(tail_room, int(min(CHUNK, W - wi) * 0.12 * fps))
        for df in range(int(-PROBE_BACK_S * fps), int(75 * fps), int(3 * fps)):
            ff = t + df
            if ff < 0 or ff + room >= F:
                continue
            sc, aw = probe(emission, ratio, ff, wi, CHUNK)
            if sc > best[0]:
                best = (sc, aw)
        if best[0] >= LOCK and best[1]:
            aw = best[1]
            first_lock = first_lock or aw
            anchors.append((wi, aw[0][1]))
            t = aw[-1][2]  # expected-next = last aligned word's end
            wi += CHUNK
            skips = 0
            last_good_wi, last_good_t = wi, t
            lost, rewinds, frontier = False, 0, None
        else:
            wi += CHUNK
            skips += 1
            if skips > 6:  # lost the thread — try a structural re-lock
                # Its inputs are fixed until the next lock, so one try per
                # loss is the whole answer.
                recovered = (
                    resync_at_section(emission, ratio, bounds, last_good_wi, last_good_t)
                    if not lost
                    else None
                )
                lost = True
                if recovered:
                    recovered_wi, aw = recovered
                    first_lock = first_lock or aw
                    anchors.append((recovered_wi, aw[0][1]))
                    t = aw[-1][2]
                    wi = recovered_wi + CHUNK
                    last_good_wi, last_good_t = wi, t
                    lost, rewinds, frontier = False, 0, None
                    log(
                        f"  phase 1: re-locked at word {recovered_wi}/{W}, "
                        f"{aw[0][1] * ratio:.0f}s"
                    )
                elif last_good_wi > 0 and rewinds < REWINDS:
                    # Mid-book only: before the first lock the unread text
                    # is front matter, and skipping it is right.
                    rewinds += 1
                    frontier = frontier or wi
                    wi = last_good_wi
                    t = last_good_t + rewinds * int(REWIND_S * fps)
                elif frontier:
                    wi, t, frontier = frontier, last_good_t + int(20 * fps), None
                else:
                    t += int(20 * fps)
                skips = 0
    t_p1 = time.time()
    log(f"  phase 1: {len(anchors)} anchors over {W} words in {t_p1 - t_emit:.0f}s")
    if anchors and anchors[0][0] > 0:
        opening, f_first = lead_in(emission, ratio, anchors[0][0], first_lock)
        if opening:
            anchors = [*opening, (anchors[0][0], f_first), *anchors[1:]]
            log(
                f"  lead-in: {len(opening)} step(s) back to word {opening[0][0]}, "
                f"{opening[0][1] * ratio:.0f}s"
            )

    # -------- Phase 2: bounded fine-align between anchors --------
    byword: dict[int, tuple[int, int, float]] = {}
    if len(anchors) >= 2:
        for ai, (w0, f0) in enumerate(anchors):
            if ai + 1 < len(anchors):
                w1, f1 = anchors[ai + 1]
            else:
                w1, f1 = min(W, w0 + CHUNK), min(F, f0 + int(40 * fps))
            # The cap that keeps sparse-anchor gaps from OOMing the worker —
            # see MAX_GAP_S. align() already trims the word count to the
            # frame budget, so bounding the frames bounds the whole trellis.
            f1 = min(f1, f0 + int(MAX_GAP_S * fps))
            for g, bf, ef, sc in align(emission, f0, f1 + int(4 * fps), w0, w1 + 2):
                byword[g] = (bf, ef, sc)

    def section_of(frame: int) -> int:
        for si in range(len(bounds) - 1):
            if bounds[si] <= frame < bounds[si + 1]:
                return si + 1
        return len(bounds) - 1

    # Reshape the word alignment two ways from the same data:
    #   words[anchor]   — every aligned word, in order: the granularity-agnostic
    #                     archive, so any future cut (coarser, finer, or
    #                     word-karaoke) is a re-derive, never a re-align.
    #   phrases[anchor] — one begin per phrase (its first aligned word): the cut
    #                     the player renders today. Phrase 0 starts the paragraph.
    word_arch: dict[str, list] = {}
    for g in sorted(byword):
        bf, _ef, sc = byword[g]
        aid = frags[wpar[g]]["id"]
        word_arch.setdefault(aid, []).append([round(bf * ratio, 2), words[g], round(sc, 3)])

    # group aligned words by (paragraph, phrase) to get each phrase's start
    seen: dict[tuple[int, int], list[float]] = {}
    for g in sorted(byword):
        bf, _ef, sc = byword[g]
        key = (wpar[g], wphrase[g])
        if key not in seen:
            seen[key] = [bf, sc, 1]  # first word: begin frame, conf sum, count
        else:
            seen[key][1] += sc
            seen[key][2] += 1
    phrase_rows: dict[str, list] = {}
    phrase_confs: list[float] = []
    for (pi, pj), (bf, sc_sum, n) in sorted(seen.items()):
        aid = frags[pi]["id"]
        conf = round(sc_sum / n, 3)
        phrase_rows.setdefault(aid, []).append(
            [pj, round(bf * ratio, 2), conf, section_of(int(bf))]
        )
        phrase_confs.append(conf)

    real = [fr for fr in frags if len(fr["text"].split()) >= 2]
    placed = [fr for fr in real if fr["id"] in phrase_rows]
    confs = sorted(phrase_confs)
    med = confs[len(confs) // 2] if confs else 0.0

    # Coverage over the NARRATED SPAN, not the whole document. Prefaces,
    # introductions, glossaries, endnotes — anything the narrator skips at the
    # front or back — otherwise counts as "unplaced" and sinks a book whose
    # actual read text aligned fine (Beowulf: 86 verse paras placed, 55 prose
    # apparatus paras skipped → 61% whole-doc, but ~100% of what's narrated).
    # `lead`/`tail` guard the other failure: content that IS narrated but didn't
    # align leaves the first/last placed paragraph far from the audio's ends.
    def para_begin(aid: str) -> float:
        return min(r[1] for r in phrase_rows[aid])

    def para_end(aid: str) -> float:
        return max(
            ef * ratio
            for g, (_bf, ef, _sc) in byword.items()
            if frags[wpar[g]]["id"] == aid
        )

    def para_section(aid: str) -> int:
        """The section the paragraph's earliest phrase was placed in."""
        return min(phrase_rows[aid], key=lambda r: r[1])[3]

    span_cov, lead, tail = 0.0, audio_s, audio_s
    if placed:
        first_i, last_i = real.index(placed[0]), real.index(placed[-1])
        span_cov = len(placed) / (last_i - first_i + 1)
        # Discount whole leading sections that placed nothing, and measure the
        # lead from the start of the first section that did.
        #
        # A LibriVox dramatic reading opens by reading out who plays whom, and
        # that cast list is correctly absent from the book, so it correctly
        # locks nothing — but as absolute seconds from t=0 it reads as minutes
        # of narrated content that failed to align, which is the opposite of
        # what MAX_LEAD_S is for. Measured across tale.fyi's catalog
        # (2026-09-14): of 194 books with narration and no read-along, 14 were
        # refused on lead alone at 125-300s while placing 96-99% of the
        # document at span 1.000 — eleven of them plays, Hamlet and Othello
        # among them.
        #
        # Deliberately narrow. Only a *complete* leading section that placed
        # nothing is discounted, and a section can only be three things: a cast
        # list, a reader's introduction, or front matter this edition does not
        # carry. A spoken intro *inside* the first placed section still counts
        # in full, which is the case the gate was built for — a book whose
        # opening chapter fails to lock must still be caught.
        #
        # And only a *short* one. A cast list is a few minutes; when the
        # unplaced leading audio is longer than that it is not a cast list but
        # an act — Edward II's recording opens with 49 minutes of Act 1 in the
        # same section as the cast list, the act failed to lock, and the
        # discount hid it: the book shipped with its first act silent
        # (2026-09-17, eight plays). Past MAX_DISCOUNT_S the lead counts in
        # full and the lead gate says what happened.
        opening = para_section(placed[0]["id"])
        skipped = bounds[opening - 1] * ratio if opening >= 1 else 0.0
        if skipped > MAX_DISCOUNT_S:
            skipped = 0.0
        lead = max(0.0, para_begin(placed[0]["id"]) - skipped)
        # Measure omitted audio after the final aligned word, not after the
        # beginning of its paragraph. A long final paragraph is fully narrated
        # content, not an apparent several-minute unaligned tail.
        tail = max(0.0, audio_s - para_end(placed[-1]["id"]))
        log(
            f"  span: {len(placed)}/{last_i - first_i + 1} placed in "
            f"[{placed[0]['id']}..{placed[-1]['id']}] "
            f"({100 * span_cov:.0f}%), lead {lead:.0f}s"
            + (f" (+{skipped:.0f}s in {opening - 1} unplaced leading section"
               f"{'s' if opening > 2 else ''})" if skipped > 0 else "")
            + f", tail {tail:.0f}s"
        )
    # The ends of the *narrative*: where the narration starts and stops among
    # the paragraphs that are not apparatus. Section ids come from Standard
    # Ebooks' own file names, so the apparatus is legible by prefix — on the
    # paragraph id (`endnotes-p12`) or, for a body re-anchored with
    # content-derived ids (`zz4w--h9vj09`), on the section name the frag
    # carries (`footnotes`). Before TAL-625 only the id was read, and a
    # re-anchored book's footnotes counted as narrative nobody reached.
    # ...unless the rule would swallow most of the book: a Gutenberg-sourced
    # play once arrived with its whole text under a section named
    # `dramatis-personae`. Apparatus is the margin of a book, never its bulk.
    body = [
        fr
        for fr in real
        if not APPARATUS_RE.match(fr["id"])
        and not (fr["section"] and APPARATUS_RE.match(fr["section"]))
    ]
    if len(body) * 2 < len(real):
        body = real
    body_placed = [fr for fr in placed if fr in body]
    start_gap = end_gap = None
    if body_placed:
        first_b = body.index(body_placed[0])
        last_b = body.index(body_placed[-1])
        start_gap = round(first_b / len(body), 3)
        end_gap = round((len(body) - 1 - last_b) / len(body), 3)
    # monotonicity across all phrase begins in document order
    flat = [
        row[1]
        for fr in frags
        if fr["id"] in phrase_rows
        for row in sorted(phrase_rows[fr["id"]])
    ]
    inv = sum(1 for a, b in zip(flat, flat[1:]) if b < a - 1)
    total_t = time.time() - t0
    log(
        f"done: {audio_s:.0f}s audio in {total_t:.0f}s on {DEV} "
        f"({t_emit - t0:.0f}s emit + {t_p1 - t_emit:.0f}s phase1 + "
        f"{time.time() - t_p1:.0f}s phase2); "
        f"placed {len(placed)}/{len(real)} paras, {len(phrase_confs)} phrases, "
        f"median_conf {med:.2f}, inversions {inv}"
    )
    json.dump(
        {
            "phrases": phrase_rows,
            "words": word_arch,
            "meta": {
                "paras": len(real),
                "placed": len(placed),
                # How far into the narrative the narration starts, and how far
                # short of its end it stops, as fractions of the narrative's
                # paragraphs (see gate.ts, MAX_END_GAP). Apparatus is left out
                # of the measure on both sides: endnotes, appendices, prefaces
                # and cast lists are the parts a narrator legitimately skips,
                # and they sit exactly at the ends, so counting them would
                # refuse Beowulf for its endnotes while the measure exists to
                # refuse The Idiot for stopping at volume one. None when
                # nothing placed.
                "start_gap": start_gap,
                "end_gap": end_gap,
                "span_coverage": round(span_cov, 3),
                "lead_s": round(lead, 1),
                "tail_s": round(tail, 1),
                "phrases": len(phrase_confs),
                "median_conf": med,
                "inversions": inv,
                "audio_s": round(audio_s),
                "sections": len(section_files),
                "device": DEV,
                "model": MODEL,
                # What judged this book, so a stored verdict stays interpretable
                # after any of it moves. torch and torchaudio are locked now
                # (uv.lock), so they move only in a commit — but a verdict
                # outlives the environment that produced it, and old verdicts
                # predate the lock entirely, so each one still names its own.
                "tale_align": VERSION,
                "worker_sha": WORKER_SHA,
                "torch": torch.__version__,
                "torchaudio": torchaudio.__version__,
                # The tokenizer these times were computed with. A consumer that
                # re-derives the word cut from the text has to normalize it the
                # same way or its highlights land a word off; this is the record
                # of which rule to use.
                "language": LANGUAGE,
            },
        },
        sys.stdout,
    )


main()
