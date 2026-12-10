"""Shared context-dependent fiction/nonfiction classification.

Ambiguous genres ("classic fiction", "young adult fiction", "children's fiction")
default to fiction in the Genre DB, but a book carrying ONLY ambiguous fiction
genres alongside nonfiction genres (e.g. "classic fiction" + "history" for
"A Brief History of Time") is really nonfiction. This module resolves that at
analysis time, where the full set of a book's genres is available.

Goodreads `Bookshelves` shelf names supply an additional WEAK signal: shelf
`"fiction"` / `"nonfiction"` booleans and canonical shelf genres act as
tiebreakers only — they never override clear API genre signals, so a user who
shelves "Sapiens" as "fiction" can't flip a book with real nonfiction genres.

Used by core/services/dna/__init__.py (calculate_full_dna) and
core/views/_enrichment_stats.py (_compute_enrichment_stats) so both counting paths share
one vocabulary and one resolution policy. The views helper has no CSV context
and passes no shelf data — the defaults keep its behaviour unchanged.
"""

from itertools import repeat

from ..dna_constants import (
    ALIAS_EXTRA_GENRES,
    AMBIGUOUS_FICTION_GENRES,
    AMBIGUOUS_TO_NONFICTION,
    CANONICAL_GENRE_MAP,
    FICTION_GENRES,
    NONFICTION_GENRES,
)

_NO_SHELF_SIGNALS = (False, False, frozenset())


def canonicalize_genre_names(genre_names):
    """Map an iterable of raw genre names to a set of canonical genre names."""
    return {CANONICAL_GENRE_MAP.get(g, g) for g in genre_names}


def resolve_genre_names(genre_names):
    """Canonicalize one book's genre names and correct the fiction/nonfiction axis.

    The Genre DB stores the fiction default for ambiguous genres ("classic
    fiction", never "classic nonfiction"), so raw names lie about the axis for
    nonfiction classics. This resolves the axis from the book's full genre set
    (same policy as the dashboard split, minus shelf signals, which similarity
    and recommendations don't have) and swaps ambiguous names to their
    nonfiction variants when the set classifies as nonfiction.

    Returns a deduplicated list preserving input order. Use this instead of
    reading Genre.name raw anywhere genres feed scoring, matching, or display.
    """
    ordered = []
    seen = set()
    for name in genre_names:
        canonical = CANONICAL_GENRE_MAP.get(name, name)
        if canonical not in seen:
            seen.add(canonical)
            ordered.append(canonical)
    if classify_genres(seen) == "nonfiction":
        return [AMBIGUOUS_TO_NONFICTION.get(g, g) for g in ordered]
    return ordered


def resolve_genre_labels(genre_names, shelf_fiction=False, shelf_nonfiction=False, shelf_genres=frozenset()):
    """Multiplicity-preserving variant of resolve_genre_names, with shelf signals.

    Used by the two top_genres builders (calculate_full_dna and the poll-time
    recompute in core/views/_enrichment_stats.py), which count every raw occurrence and
    have shelf context available. Both MUST resolve identically or the
    top-genres labels flip between generation and live-enrichment polls.
    """
    canonical_list = [CANONICAL_GENRE_MAP.get(g, g) for g in genre_names]
    classification = classify_genres(
        set(canonical_list),
        shelf_fiction=shelf_fiction,
        shelf_nonfiction=shelf_nonfiction,
        shelf_genres=shelf_genres,
    )
    if classification == "nonfiction":
        return [AMBIGUOUS_TO_NONFICTION.get(g, g) for g in canonical_list]
    return canonical_list


def parse_shelf_signals(raw_bookshelves):
    """Parse a Goodreads `Bookshelves` cell into (shelf_fiction, shelf_nonfiction, shelf_genres).

    The column is comma-separated (e.g. "read, fiction, favorites"). `"fiction"`
    and `"nonfiction"`/`"non-fiction"` are special-cased as boolean signals —
    "fiction" sits in EXCLUDED_GENRES (API false-positive guard) and the
    nonfiction spellings must stay weak booleans rather than becoming canonical
    genres in the combined set. Other shelf names resolve through
    CANONICAL_GENRE_MAP; non-genre shelves ("read", "owned", ...) fall out.
    """
    shelf_fiction = False
    shelf_nonfiction = False
    shelf_genres = set()
    if not raw_bookshelves:
        return _NO_SHELF_SIGNALS
    for shelf in str(raw_bookshelves).split(","):
        shelf_clean = shelf.strip().lower()
        if shelf_clean == "fiction":
            shelf_fiction = True
        elif shelf_clean in ("nonfiction", "non-fiction"):
            shelf_nonfiction = True
        elif shelf_clean in CANONICAL_GENRE_MAP:
            shelf_genres.add(CANONICAL_GENRE_MAP[shelf_clean])
            shelf_genres |= ALIAS_EXTRA_GENRES.get(shelf_clean, set())
    return shelf_fiction, shelf_nonfiction, frozenset(shelf_genres)


def classify_genres(canonical, shelf_fiction=False, shelf_nonfiction=False, shelf_genres=frozenset()):
    """Classify a set of canonical genre names as "fiction", "nonfiction", or None.

    Resolution order (context-dependent, per the genre-accuracy plan; shelf
    signals are weak tiebreakers consulted ONLY when the genre sets provide no
    clear signal):
    1. ONLY ambiguous fiction genres + a nonfiction signal → nonfiction
       (e.g. {"classic fiction", "history"})
    2. Any unambiguous fiction genre → fiction
       (e.g. {"classic fiction", "history", "fantasy"} — historical fantasy)
    3. Any nonfiction genre → nonfiction
    4. Shelf "nonfiction" → nonfiction (no API signal, trust the shelf;
       also disambiguates ambiguous-only sets like {"classic fiction"})
    5. Shelf "fiction", or only ambiguous fiction genres → fiction
    6. Empty or unmatched set, no shelf signal → None (caller decides)
    """
    combined = canonical | shelf_genres
    ambiguous_fiction = combined & AMBIGUOUS_FICTION_GENRES
    unambiguous_fiction = combined & (FICTION_GENRES - AMBIGUOUS_FICTION_GENRES)
    has_nonfiction = bool(combined & NONFICTION_GENRES)

    if ambiguous_fiction and has_nonfiction and not unambiguous_fiction:
        return "nonfiction"
    if unambiguous_fiction:
        return "fiction"
    if has_nonfiction:
        return "nonfiction"
    if shelf_nonfiction:
        return "nonfiction"
    if shelf_fiction or ambiguous_fiction:
        return "fiction"
    return None


def count_fiction_nonfiction(genre_sets, shelf_signals=None):
    """Count fiction/nonfiction/defaulted books across an iterable of canonical genre sets.

    `shelf_signals`, when given, is an iterable aligned with `genre_sets` of
    (shelf_fiction, shelf_nonfiction, shelf_genres) triples as produced by
    `parse_shelf_signals`. Callers without shelf data (e.g. the views helper)
    omit it and get pure API-genre classification.

    Returns (fiction_count, nonfiction_count, defaulted_count), which always sum
    to the number of sets processed. Books with no classifiable genres land in
    defaulted_count. An ambiguous-only set ("classic fiction" alone) counts as
    fiction (classify_genres rule 5): on prod about 43 of 45 such books are novels.
    """
    if shelf_signals is None:
        shelf_signals = repeat(_NO_SHELF_SIGNALS)
    fiction_count = 0
    nonfiction_count = 0
    defaulted_count = 0
    for canonical, (shelf_fiction, shelf_nonfiction, shelf_genres) in zip(genre_sets, shelf_signals):
        classification = classify_genres(
            canonical, shelf_fiction=shelf_fiction, shelf_nonfiction=shelf_nonfiction, shelf_genres=shelf_genres
        )
        if classification == "fiction":
            fiction_count += 1
        elif classification == "nonfiction":
            nonfiction_count += 1
        else:
            defaulted_count += 1
    return fiction_count, nonfiction_count, defaulted_count
