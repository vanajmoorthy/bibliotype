import logging

from ..analytics.events import track_vibe_generation_completed, track_vibe_generation_failed
from . import _llm

logger = logging.getLogger(__name__)

# Brand highlight colours for the vibe banner. One is chosen at generation time
# and persisted in dna_data so the vibe keeps its colour on every load.
# No pink — the share button next to the vibe is already pink.
VIBE_COLORS = ["#40e7aa", "#ffa75e", "#8bbfff"]


def _compare(value, typical, unit, more, less, ratio=1.25):
    """'more'/'less' phrasing when value is clearly away from typical, else None."""
    if not value or not typical:
        return None
    if value >= typical * ratio:
        return f"{more} ({round(value)} {unit} vs a typical {round(typical)})"
    if value <= typical / ratio:
        return f"{less} ({round(value)} {unit} vs a typical {round(typical)})"
    return None


def _vibe_facts(dna: dict) -> list:
    """What stands out about the reader's library, for the vibe prompt.

    The model needs real material to joke about; with only genres to go on, it
    pads the line with stock whimsy (odd socks, cups of tea). But every library
    has *a* longest book and *a* most-disputed rating, so those are only passed
    on when they are actually unusual: otherwise every vibe becomes the same
    "lugging a huge tome" or "one-star contrarian" joke. Every field is
    optional, since Goodreads and StoryGraph exports carry different data.
    """
    facts = []
    stats = dna.get("user_stats") or {}
    community = dna.get("community_averages") or {}

    runners_up = [t.get("type") for t in (dna.get("top_reader_types") or [])[1:3] if isinstance(t, dict)]
    if any(runners_up):
        facts.append(f"Also scores highly as: {', '.join(r for r in runners_up if r)}")
    genres = [g[0] for g in (dna.get("top_genres") or [])[:5]]
    if genres:
        facts.append(f"Top genres: {', '.join(genres)}")
    authors = [a[0] for a in (dna.get("top_authors") or [])[:3]]
    if authors:
        facts.append(f"Most-read authors: {', '.join(authors)}")

    split = dna.get("fiction_nonfiction_split") or {}
    fic, nonfic = split.get("fiction_count") or 0, split.get("nonfiction_count") or 0
    if fic + nonfic >= 10:
        share = fic / (fic + nonfic)
        if share >= 0.9:
            facts.append("Reads almost nothing but fiction")
        elif share <= 0.25:
            facts.append("Reads mostly nonfiction")

    # Only a heavy reader is passed on. A low count usually means someone logs
    # few books rather than reads slowly, and "reads slowly" made the model
    # write "taking six months to finish one book" for every light logger.
    per_year, typical_per_year = stats.get("avg_books_per_year"), community.get("avg_books_per_year")
    if per_year and typical_per_year and per_year >= typical_per_year * 1.5:
        facts.append(
            f"Reads far more than most ({round(per_year)} books a year vs a typical {round(typical_per_year)})"
        )
    length = _compare(
        stats.get("avg_book_length"),
        community.get("avg_book_length"),
        "pages on average",
        "Prefers long books",
        "Prefers short books",
        ratio=1.15,
    )
    if length:
        facts.append(length)
    year, typical_year = stats.get("avg_publish_year"), community.get("avg_publish_year")
    if year and typical_year and abs(year - typical_year) >= 15:
        facts.append(
            f"Reads {'older' if year < typical_year else 'newer'} books than most "
            f"(average publication year {round(year)} vs a typical {round(typical_year)})"
        )

    # One long-book fact is plenty; two make every vibe a "huge book" joke
    longest = dna.get("longest_book") or {}
    if (
        not (length or "").startswith("Prefers long")
        and longest.get("title")
        and (longest.get("page_count") or 0) >= 1000
    ):
        facts.append(f"Finished a {longest['page_count']}-page book: {longest['title']}")

    # average_rating_overall is "N/A" when nothing was rated
    avg_rating = dna.get("average_rating_overall")
    if isinstance(avg_rating, (int, float)) and avg_rating:
        if avg_rating >= 4.3:
            facts.append(f"A generous rater (average {avg_rating:.1f} stars)")
        elif avg_rating <= 3.3:
            facts.append(f"A harsh rater (average {avg_rating:.1f} stars)")
    diff = dna.get("avg_rating_difference")
    if isinstance(diff, (int, float)) and diff >= 0.8 and dna.get("controversial_books_count"):
        facts.append(f"Often disagrees with other readers' ratings (average gap {diff:.1f} stars)")
        for book in (dna.get("top_controversial_books") or [])[:1]:
            if book.get("Title") and book.get("my_rating") is not None and book.get("average_rating") is not None:
                facts.append(
                    f"Biggest disagreement: {book['Title']} "
                    f"(gave it {book['my_rating']:g}, other readers {float(book['average_rating']):.1f})"
                )

    mainstream = dna.get("mainstream_score_percent")
    if isinstance(mainstream, (int, float)):
        if mainstream >= 75:
            facts.append("Reads mostly popular, widely-read books")
        elif mainstream <= 30:
            facts.append("Reads mostly obscure books few others have read")
            niche = dna.get("most_niche_book") or {}
            if niche.get("title"):
                facts.append(f"Most obscure read: {niche['title']}")
    rereads = (dna.get("reader_type_csv_context") or {}).get("reread_count") or 0
    if rereads >= 5:
        facts.append(f"Rereads a lot ({rereads} rereads)")

    moods = [m[0] for m in (dna.get("mood_distribution") or [])[:4]]
    if moods:
        facts.append(f"Self-reported moods: {', '.join(moods)}")
    paces = [p[0] for p in (dna.get("pace_distribution") or [])[:1]]
    if paces:
        facts.append(f"Preferred pace: {paces[0]}")
    return facts


def create_vibe_prompt(dna: dict) -> str:
    """Prompt for a one-sentence, affectionately roasting 'reading vibe'."""
    reader_type = dna.get("reader_type", "Eclectic Reader")
    facts = "\n".join(f"- {f}" for f in _vibe_facts(dna)) or "- (no further details)"

    return f"""
You write one-line reading vibes: a friend who has actually looked at someone's bookshelf, affectionately roasting their taste. Wry, specific and literary, never random.

**What you know about this reader (private: use it, never quote it):**
- Reader type: {reader_type}
{facts}

**How to write it:**
1. Pick the one fact above that is most telling or funniest about this particular reader. Genres and authors are often the richest material.
2. Turn it into ONE concrete image or scene of this person as a reader: what they do, carry, say or defend.
3. Every detail must come from their reading. No props or quirks that have nothing to do with books (no socks, cardigans, cats, tea, candles, blankets, plants).
4. One idea only. Don't bolt a second, unrelated clause on with "while" or "and also".

**Rules:**
- 8-18 words, all lowercase, British English spelling, no full stop at the end.
- Never name a book title, author or genre. Allude to them instead ("a dead russian", "dragons", "a founding father").
- Never assume the reader's gender: no he/she/his/her.
- Describe the reader; don't address them: no "you" or "your".
- Don't joke about how long they take to read a book.
- It must make literal sense: you finish a book, not a "rocket scientist".
- Funny but not cringey: dry, observational, no puns, no exclamation marks.
- Vary the shape: don't default to "the one who..." or to someone carrying a big book somewhere.
- Write three candidates built on three different facts, then choose the most specific and funniest.
- Output ONLY a JSON object: {{"candidates": ["...", "...", "..."], "vibe_phrases": ["<the chosen one>"]}}

**GOOD (each comes from something real about the reader):**
- "explaining the roman empire at dinner and losing the table" (history nonfiction)
- "has strong opinions about which spaceship would win and a spreadsheet to back it up" (science fiction)
- "gave the book everyone loved two stars and is still defending it in the group chat" (often disagrees with ratings)
- "reads exclusively authors who have been dead for at least a century" (older books than most)
- "staring out of train windows like a protagonist between chapters" (literary fiction)

**BAD (do NOT write like this):**
- "you enjoy reading fantasy books" (generic, says nothing)
- "saving the universe with heavily sarcastic footnotes while wearing odd socks" (the socks have nothing to do with their reading, and it glues two ideas together)
- "a cosy soul curled up with tea and a good book" (stock imagery that fits anyone)
- "you spent the weekend taking three decades to finish a single rocket scientist" (addresses the reader, jokes about reading speed, and doesn't make sense)
"""


def generate_vibe_with_llm(dna: dict) -> list:
    """
    Generates a creative "vibe" for the user's DNA via the LLM provider chain.
    """
    prompt = create_vibe_prompt(dna)
    result = _llm.complete_json(prompt)

    if result.error_type == "NotConfigured":
        return None

    if result.data is None:
        track_vibe_generation_failed(
            model=result.model,
            provider=result.provider,
            error_type=result.error_type,
            error_message=result.error_message,
            latency_ms=result.latency_ms,
        )
        return None

    vibe_phrases = result.data.get("vibe_phrases", []) if isinstance(result.data, dict) else None
    if isinstance(vibe_phrases, list) and vibe_phrases and all(isinstance(p, str) for p in vibe_phrases):
        track_vibe_generation_completed(
            model=result.model,
            provider=result.provider,
            latency_ms=result.latency_ms,
            prompt_chars=len(prompt),
            response_chars=result.response_chars,
        )
        # The dashboard shows a single sentence; keep only the first even if
        # the model over-delivers.
        return vibe_phrases[:1]

    logger.error(f"Vibe response had unexpected format ({result.response_chars} chars from {result.model})")
    track_vibe_generation_failed(
        model=result.model,
        provider=result.provider,
        error_type="UnexpectedFormat",
        error_message=f"vibe_phrases missing or not a list of strings ({result.response_chars} chars)",
        latency_ms=result.latency_ms,
    )
    return None
