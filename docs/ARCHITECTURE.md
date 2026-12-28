# How Bibliotype Works

Bibliotype takes a CSV export of your reading history from Goodreads or StoryGraph and turns it into a "Reading DNA" dashboard. It works out what kind of reader you are, writes a one-line AI vibe for your taste, compares your habits with the community, and recommends books from readers who share your taste.

This document walks through each system and the reasoning behind it. References name the file and symbol rather than line numbers, which drift; find a symbol with `grep -n "<symbol>" <file>`.

---

## Table of Contents

1. [The Upload Pipeline](#1-the-upload-pipeline)
2. [The DNA Analysis Engine](#2-the-dna-analysis-engine)
3. [Reader Type Classification](#3-reader-type-classification)
4. [Book Syncing and Normalisation](#4-book-syncing-and-normalisation)
5. [Book Enrichment: Open Library and Google Books](#5-book-enrichment-open-library-and-google-books)
6. [The Genre System](#6-the-genre-system)
7. [Author Mainstream Detection](#7-author-mainstream-detection)
8. [Publisher Research](#8-publisher-research)
9. [AI Vibe Generation](#9-ai-vibe-generation)
10. [The Percentile Engine](#10-the-percentile-engine)
11. [Top Books Scoring](#11-top-books-scoring)
12. [The Recommendation Engine](#12-the-recommendation-engine)
13. [User Similarity](#13-user-similarity)
14. [Anonymous vs Authenticated Flows](#14-anonymous-vs-authenticated-flows)
15. [The Anonymisation Pipeline](#15-the-anonymisation-pipeline)
16. [Caching](#16-caching)
17. [Analytics and Observability](#17-analytics-and-observability)
18. [The Frontend](#18-the-frontend)
19. [Infrastructure and Deployment](#19-infrastructure-and-deployment)
20. [Testing](#20-testing)

---

## 1. The Upload Pipeline

The user drops a Goodreads or StoryGraph export on the home page, and the form posts it to `upload_view` in `core/views/upload.py`.

### Validation

Before any work is queued, the view checks:

- **Extension and size**: the file must end in `.csv` and be under 10MB.
- **Shape**: pandas reads at most 50,000 rows. More than 100 columns is rejected, and `validate_csv_columns` (`core/services/dna/csv_parser.py`) checks that the headers look like a Goodreads or StoryGraph export. An oversized file is truncated to the row cap before it is handed on.
- **Rate limit**: anonymous uploads are limited to 5 per 10 minutes per IP. Logged-in users are instead limited by the in-flight guard below.

### Authenticated vs Anonymous

**Authenticated users:**
1. An in-flight marker (`dna_task_inflight_{user_id}`, 30-minute TTL) is claimed atomically. If one already exists, the upload is refused with a "still processing" message instead of revoking the earlier task, which could leave row locks held and stall the new one.
2. An upload nonce is stored so enrichment tasks from earlier uploads can tell they have been superseded.
3. `generate_reading_dna_task.delay(csv_content, user.id)` is dispatched and its ID saved as `UserProfile.pending_dna_task_id`.
4. The user is redirected to `/dashboard/?processing=true`, which shows a progress screen.

**Anonymous users:**
1. The session is saved so it has a key, then `generate_reading_dna_task.delay(csv_content, None, session_key)` is dispatched.
2. The task ID is stored in the session as `anonymous_task_id`, and `task_owner_{task_id}` in the cache binds the task to that session key so nobody else can claim the result.
3. The user is redirected to `/task/<task_id>/`, a polling page.

### Progress Tracking

The task passes a `progress_cb` into the analysis engine, which calls `self.update_state(state="PROGRESS", meta={...})` with the current count, total and stage name ("Parsing your library", "Syncing books", "Crunching stats", "Finishing up").

The frontend polls every 10 seconds and tweens the bar towards the target every 300ms, so irregular polling never causes jumps. When no exact percentage is available, it uses an optimistic cap per stage (70% while syncing, 90% while crunching, 98% while finishing). A heading cycles through four messages every 4 seconds (`partials/cycling_messages.html`).

---

## 2. The DNA Analysis Engine

The entry point is `calculate_full_dna()` in `core/services/dna/__init__.py`. It orchestrates sibling modules in `core/services/dna/`: `csv_parser`, `book_sync`, `currently_reading`, `reader_type`, `stats`, `vibe`, `enrichment_budget` and `persistence`. It takes a CSV string and returns a large dictionary (the "DNA", typed as `ReadingDNA` in `types.py`) holding everything the dashboard needs.

### Parsing

1. The CSV is loaded into a DataFrame and `_detect_and_normalize_csv` identifies the source. StoryGraph columns are renamed to their Goodreads equivalents (`STORYGRAPH_TO_GOODREADS`), so everything downstream sees one schema.
2. Only rows on the `read` shelf are kept. Rereads are counted first, then rows with the same title and author are deduplicated.
3. Currently-reading books and custom shelves are extracted separately.
4. An empty read shelf, or fewer than `MIN_BOOKS_FOR_DNA` (3) distinct books, raises `CSVValidationError` with a user-facing message.
5. Numeric and date columns are coerced (`_coerce_columns`), with blanks becoming nulls.

### Library Fingerprint

The engine hashes the sorted `title + author` strings with SHA256. If a returning user's library hasn't changed, the hash matches the stored `vibe_data_hash` and the LLM call is skipped (see [section 9](#9-ai-vibe-generation)).

### Stages

After parsing, the pipeline:

1. **Syncs books**: creates or updates Author, Book and UserBook rows, enriching new books inline where the time budget allows ([section 4](#4-book-syncing-and-normalisation)).
2. **Classifies genres**: canonicalises each book's genres, resolves them on the fiction/nonfiction axis, and counts the fiction/nonfiction split ([section 6](#6-the-genre-system)).
3. **Assigns a reader type** ([section 3](#3-reader-type-classification)).
4. **Computes statistics**: totals, averages, books per year, and community percentiles ([section 10](#10-the-percentile-engine)).
5. **Finds book extremes**: the most niche read (lowest `global_read_count`), the longest and shortest books.
6. **Analyses ratings**: distribution, average, and the books where the user disagrees most with the community average.
7. **Analyses reviews**: VADER sentiment to find the most positive and most negative review.
8. **Computes the mainstream score**: the percentage of books by a mainstream author or from a mainstream publisher.
9. **Reads StoryGraph moods and pace**, where present.
10. **Attaches the reading vibe** ([section 9](#9-ai-vibe-generation)).
11. **Persists**: for a user, top books are calculated and the DNA saved to `UserProfile`; for an anonymous visitor, it goes into `AnonymousUserSession`.

The output dictionary has around 50 keys. The main groups are `user_stats`, `bibliotype_percentiles`, `community_averages`, `reader_type` and `top_reader_types`, `top_genres` and `top_authors`, the ratings and review fields, `stats_by_year`, `mainstream_score_percent`, `fiction_nonfiction_split`, the book extremes, currently-reading data, `reading_vibe` and `vibe_data_hash`. `ReadingDNA` in `core/services/dna/types.py` is the full schema.

---

## 3. Reader Type Classification

Every user is assigned one of 19 reader types, or one of two fallbacks: Eclectic Reader or Budding Reader. Scoring lives in `assign_reader_type()` in `core/services/dna/reader_type.py`; thresholds, tiebreak order and descriptions live in `core/dna_constants.py`.

### How Scoring Works

Each type gets a 0-100 score from `score_ramp(value, floor, saturation)`: 0 below the floor, 100 at or above saturation, and linear in between. The `(floor, saturation)` pair for each type is in `READER_TYPE_THRESHOLDS`.

Most signals are a share of the library, not a raw count, so a 40-book library and a 400-book library are judged on the same scale. Each signal is guarded by `MIN_SIGNAL_BOOKS` (10): if fewer than 10 books carry that signal (for example, fewer than 10 books with page counts), the types that depend on it score 0.

The highest score wins. If no type reaches `MIN_WINNING_SCORE` (30), the user is an **Eclectic Reader**, or a **Budding Reader** when the library has fewer than `MIN_SIGNAL_BOOKS` books (every signal is gated off below that, so calling a small library eclectic would be a guess). Exact ties are broken by `READER_TYPE_TIEBREAK_ORDER`, which puts the rarer, more specific types first.

### The Reader Types

| Type | Signal |
|---|---|
| **Fantasy Fanatic** | Share of genre-enriched books tagged fantasy, science fiction, dystopian or adventure. |
| **Mystery Maven** | Share tagged thriller, mystery or true crime. |
| **Romance Reveller** | Share tagged romance. |
| **History Hound** | Share tagged history, historical fiction or biography. |
| **Literary Luminary** | Share tagged literary fiction or classic fiction. |
| **Sonnet Slinger** | Share tagged poetry. |
| **Non-Fiction Ninja** | Share tagged non-fiction, memoir, true crime, essays, classic nonfiction, nature or social science. |
| **Philosophical Philomath** | Share tagged philosophy. |
| **Self Help Scholar** | Share tagged self-help. |
| **Author Loyalist** | Largest single-author share of unique (title, author) rows, with author names normalised. |
| **Tome Tussler** | Share of books over 490 pages. |
| **Novella Navigator** | Share of books under 200 pages. |
| **Classics Collector** | Share of books published before 1970. |
| **Modern Maverick** | Share of books published in the last six years. |
| **Small Press Supporter** | Share of books from non-mainstream publishers. |
| **Comfort Rereader** | Share of the library that has been reread. |
| **Series Slayer** | Share of titles with Goodreads series notation, e.g. "(Series, #2)". Not earnable from StoryGraph uploads. |
| **Rapacious Reader** | Average books read per year (a raw rate, not a share). |
| **Versatile Valedictorian** | Number of "solid" genres, each covering at least 3% of genre-enriched books and at least 2 books. |
| **Eclectic Reader** | Fallback when no type scores 30 or more in a library of 10+ books. |
| **Budding Reader** | Fallback for libraries under 10 books, where no signal can fire yet. |

Genre-based types use canonical, axis-resolved genre sets, not raw API subjects, so "urban fantasy", "wizards" and "magic" all count towards Fantasy Fanatic because they map to the canonical "fantasy" genre.

Each user also gets explanatory text, picked at random from the descriptions for their type in `READER_TYPE_DESCRIPTIONS`.

---

## 4. Book Syncing and Normalisation

For every book in the CSV, `sync_read_books` in `core/services/dna/book_sync.py` creates or updates shared database records. This is how the app builds its catalogue.

### Normalisation

- **Authors**: `Author._normalize()` lowercases the name and strips punctuation and all whitespace, so "J.R.R. Tolkien" and "JRR Tolkien" both become `jrrtolkien`. Authors are looked up with `get_or_create` on `normalized_name`. A new author triggers `check_author_mainstream_status_task` in the background ([section 7](#7-author-mainstream-detection)).
- **Books**: `Book._normalize_title()` also removes anything in brackets or parentheses (edition markers like "(Paperback)"). A book whose ISBN-13 is already known reuses that row; otherwise it is found or created by `(normalized_title, author)`. Different editions of the same book collapse into one row.

### Threading

Rows are processed by a `ThreadPoolExecutor` with 8 workers, each with its own database connection. PostgreSQL's row locking and the unique constraints make concurrent `get_or_create` calls on Author, Book, Genre and Publisher safe. Inline API enrichment is further capped by a process-wide semaphore of 2 concurrent calls, so a large upload can't burst Open Library or Google Books.

### Read Counts

`Book.global_read_count` counts how many readers have a book, and powers "Most Niche Read". It is incremented atomically with an `F()` expression, but only once per reader: books an earlier upload from the same user or session already counted are skipped, and books dropped from a re-upload are decremented.

---

## 5. Book Enrichment: Open Library and Google Books

CSV rows arrive with little metadata: title, author, sometimes page count and year. `enrich_book_from_apis` in `core/services/book_enrichment_service.py` fills the gaps.

### Open Library

If the book has an ISBN-13, a direct `/isbn/{isbn}.json` lookup skips the search. Otherwise `/search.json` finds the work by title and author. The work record supplies raw `subjects` (genres) and the edition record supplies page count, publisher, publish date and ISBNs. Years are pulled from free-text dates with a regex, since Open Library stores "January 1, 2005", "2005" and "c2005" alike.

### Google Books

When `GOOGLE_BOOKS_API_KEY` is set, Google Books is queried by `isbn:` or, failing that, by `intitle:` and `inauthor:`. It supplies a ratings count, average rating and `categories`.

- **Merging**: Google Books genres and Open Library genres are merged, not one replacing the other. Google's categories lead because they are more reliable.
- **Retry window**: `google_books_last_checked` is stamped only after a completed exchange. A book is re-checked after 24 hours, or after 30 days once it has come back incomplete three times in a row (`enrichment_retry_window` in `core/dna_constants.py`).
- **Quota breaker**: a 429, or a 403 with a quota reason, trips a shared Redis flag that pauses all Google Books calls for an hour. Books skipped during the cooldown are left unstamped, so they are retried as soon as it lifts.

### Inline and Async Modes

- **Inline**: during an upload, new or genre-less books are enriched inside the sync workers with `quick_mode=True` (shorter HTTP timeouts), so the first dashboard render already has real genres. A 90-second wall-clock budget (`INLINE_ENRICHMENT_BUDGET_SECONDS` in `core/services/dna/enrichment_budget.py`) caps this. The timer starts lazily, so a library that is already enriched pays nothing.
- **Async**: books that fail inline, or arrive after the budget runs out, go to `enrich_book_task` (rate-limited to 60 per minute). Bulk runs such as seeding skip inline enrichment and use a separate low-priority queue.

Celery drains queues in name order: `celery` (DNA, claims, recommendations) first, then `enrichment` (interactive uploads), then `enrichment_bulk` (seeding and backfills). One big upload therefore can't hold up the next user's DNA.

---

## 6. The Genre System

A book's genre is never taken at face value. Raw genre strings arrive from four messy sources, and everything downstream (the fiction/nonfiction split, the top genres chart, reader types, similarity and recommendations) only ever sees a small canonical vocabulary.

### The Canonical Vocabulary

The data lives in `core/genre_data.py` and is re-exported from `core/dna_constants.py`.

| Structure | What it is |
|---|---|
| `GENRE_ALIASES` | The source of truth: 40 canonical genres, each with a set of aliases (about 400 in total), e.g. "whodunit" maps to `mystery`. |
| `CANONICAL_GENRE_MAP` | Derived reverse index from alias (and canonical name) to canonical genre. The lookup used everywhere. |
| `EXCLUDED_GENRES` | About 670 junk subjects dropped before matching: Library of Congress codes, character names, fictional places, formats ("large print"), awards, and over-broad terms like "fiction". A regression test ensures no canonical name or alias is ever excluded. |
| `GENRE_PRIORITY` | Every canonical genre, ordered from most specific to most generic. Decides which genres a book keeps. |
| `FICTION_GENRES` / `NONFICTION_GENRES` | The classification sets. A module-load assertion guarantees every canonical genre is in exactly one. |
| `AMBIGUOUS_FICTION_GENRES` | `classic fiction`, `young adult fiction`, `children's fiction`: fiction by default, but resolved by context (below). |
| `STORYGRAPH_TAG_TO_GENRE` | StoryGraph user tags mapped to canonical genres. |

Some alias examples: `fantasy` covers "urban fantasy", "wizards", "dragons" and "magic"; `science fiction` covers "cyberpunk", "space opera" and "time travel"; `thriller` covers "espionage", "spy stories" and "suspense"; `social science` covers "feminist theory", "race relations" and "anthropology". The old names `classics`, `young adult` and `children's literature` survive as aliases of the fiction variants, so older Genre rows never needed a migration.

### Where Raw Genres Come From

- **Open Library subjects** go through `_clean_and_canonicalize_genres`. A subject in `EXCLUDED_GENRES` is dropped. Otherwise every alias is tried as a word-boundary regex (`\b{alias}\b`), longest first, so "science fiction" matches before "science" and "science" never matches inside "social science". The first match wins, one canonical genre per subject.
- **Google Books categories** ("Fiction / Mystery / Cozy") go through `_canonicalize_google_books_categories`, which splits on `/` and delegates to the same cleaner. The first two segments are also tried as an exact compound alias (`"fiction / literary"`), because "Fiction / Literary" splits into two individually excluded tokens. This is an exact lookup rather than a regex search, otherwise an alias inside any segment would win.
- **StoryGraph tags** are mapped by `STORYGRAPH_TAG_TO_GENRE` during CSV parsing, so tagged books can skip the API lookup.
- **Goodreads shelves** (the `Bookshelves` column, not "Bookshelves with positions") are parsed by `parse_shelf_signals`. Shelf names that match a canonical genre are added to the book's genre set; the literal `fiction` and `nonfiction` shelves become tiebreaker signals only. Someone shelving "Sapiens" as `fiction` cannot override its API genres.

Subjects that match no alias and no exclusion are counted in the `UnmappedSubject` table so missing aliases can be found (`manage.py analyze_genres`).

### Picking a Book's Genres

The merged set is sorted by `GENRE_PRIORITY` and cut to the top 5. If the sixth is a specific fiction genre (fantasy, science fiction, thriller, horror, historical fiction or romance), 6 are kept. The result replaces the book's `genres` M2M.

### Fiction vs Nonfiction

One module, `core/services/genre_classification.py`, makes the call for both counting paths, so they can't drift: upload time (`calculate_full_dna`) and the dashboard's poll-time recompute while enrichment finishes (`_compute_enrichment_stats` in `core/views/_enrichment_stats.py`).

`classify_genres(canonical, shelf_fiction, shelf_nonfiction, shelf_genres)` resolves in this order:

1. Only ambiguous fiction genres plus a nonfiction genre: **nonfiction** ("A Brief History of Time" tagged `classic fiction` and `history`).
2. Any unambiguous fiction genre: **fiction** (historical fantasy stays fiction even with `history` present).
3. Any nonfiction genre: **nonfiction**.
4. A `nonfiction` shelf: **nonfiction**.
5. A `fiction` shelf, or ambiguous genres alone: **fiction**.
6. Nothing: **None**.

`count_fiction_nonfiction` turns these into three independent counts stored in `dna_data["fiction_nonfiction_split"]`: `fiction_count`, `nonfiction_count` and `defaulted_count`. Unclassifiable books are never counted as fiction; they are tracked in `defaulted_count` and left out of the pie chart, which shows "Based on X of Y books" while enrichment is still pending.

### Axis-Resolved Labels

The Genre table always stores the fiction default for ambiguous genres ("classic fiction", never "classic nonfiction"). The nonfiction variant exists only as an analysis-time label: `resolve_genre_labels` and `resolve_genre_names` swap ambiguous names for their nonfiction counterparts (`AMBIGUOUS_TO_NONFICTION`) when the book classifies as nonfiction. Top genres, reader types, similarity vectors and recommendation genre alignment all go through these resolvers, so they agree with the split. Reading `Genre.name` raw outside `genre_classification.py` is a bug waiting to happen.

### Keeping Genres Fresh

Genres on a Book row only change when it is re-enriched. After a vocabulary change, `manage.py enrich_books --process-all` re-checks every book (it also resets `google_books_last_checked` so Google Books is re-fetched). Then `manage.py regenerate_dna` rebuilds stored profiles.

**LLM backfill.** Some books get no genres from either API: Google Books says only "Fiction" (excluded as too generic) and Open Library has no usable subjects. `manage.py llm_backfill_genres` sends these books, 25 at a time, through the LLM chain ([section 9](#9-ai-vibe-generation)). The model picks 1-3 genres from the canonical list or answers "unknown"; every answer is validated in code and anything off the list is dropped.

- It is a dry run by default. `--apply` writes only to books that still have no genres at write time.
- LLM-sourced genres set `Book.genres_from_llm`, so they can be audited (there is a Book admin filter) or undone. Enrichment clears the flag when real API genres replace them.
- `--limit` and `--after-id` split the run into chunks; the summary prints the id to continue from.
- Run `regenerate_dna` afterwards so profiles pick the new genres up.

**Alias suggestions.** `suggest_genre_aliases_task` runs weekly (Sundays 04:00 UTC). It asks the LLM which canonical genre, if any, each frequent unmapped subject means, and stores the answer on the `UnmappedSubject` row for review in `analyze_genres`. Suggestions are never applied automatically: one bad alias would mislabel every book carrying that subject. A human adds good ones to `GENRE_ALIASES`.

### Known Simplifications

- `poetry` is classified as fiction. Neither axis fits well, and moving it would reshuffle splits for no real gain.
- Ambiguous genres on their own (rule 5) default to fiction. A sample of such books in production was overwhelmingly novels, so returning None would trade many right answers for a few avoided wrong ones.
- StoryGraph's `Tags` column isn't parsed for shelf-style fiction/nonfiction signals; only the tag-to-genre map applies.

---

## 7. Author Mainstream Detection

The mainstream score counts books by mainstream authors or publishers. `check_author_mainstream_status()` in `core/services/author_service.py` decides whether an author is mainstream from two numbers:

1. **Work count** from Open Library's author search.
2. **Average monthly Wikipedia pageviews**: the last 90 days from Wikimedia's pageview API, divided by 3.

There are two paths to mainstream:

- **Prolific and popular**: 10+ works and 2,000+ monthly views. This catches working commercial authors.
- **Cultural icon**: 50,000+ monthly views regardless of work count. This handles the Harper Lee case: very few books, enormous cultural presence.

The result is stored with a human-readable reason.

---

## 8. Publisher Research

Publisher names in metadata are inconsistent: "Penguin Books", "Penguin Classics" and "Penguin Press" all belong to the same parent. `publisher_service.BIG_5_PUBLISHERS` names the parents that count as mainstream (Penguin Random House, Hachette Livre, HarperCollins, Macmillan Publishers, Simon & Schuster). There is no hardcoded imprint list.

`research_publisher_mainstream_task` runs weekly (Sundays 03:00 UTC) on up to 20 publishers that are unchecked or were last checked over 90 days ago. For each, `research_publisher_identity()`:

1. Searches Wikipedia for `"{name} (publisher)"`, `"{name} (imprint)"` and `"{name}"`, taking the first non-disambiguation summary.
2. Asks the LLM chain ([section 9](#9-ai-vibe-generation)) whether the publisher is one of the Big 5 or an imprint of one, returning JSON with `is_mainstream`, `parent_company_name` and `reasoning`.

A named parent is linked as the publisher's `parent`. Looking up the facts first and letting the LLM reason over them handles obscure imprints, acquisitions and regional variants that a fixed list would miss.

---

## 9. AI Vibe Generation

The reading vibe is a single witty character sketch at the top of the dashboard, such as "the one who brings a 600-page paperback to the beach".

### The LLM Chain

Every LLM call goes through `core/services/_llm.py`, which calls [LiteLLM](https://github.com/BerriAI/litellm) with an ordered chain of free-tier models. LiteLLM handles failover, retries and cooldowns, so one rate-limited provider doesn't take a feature down. The chain is set by the `LLM_MODELS` environment variable (default `gemini/gemini-3.5-flash-lite,gemini/gemini-3.1-flash-lite,groq/qwen/qwen3.8-27b`), with `LLM_TIMEOUT_SECONDS` (default 20) and `LLM_NUM_RETRIES` (default 1). Keys come from `GEMINI_API_KEY`, `GROQ_API_KEY` or `CEREBRAS_API_KEY`; at least one model in the chain needs a key. `generate_json()` returns `None` on any failure, and the helper strips markdown fences and stray prose from weaker models before parsing.

### The Prompt

`generate_vibe_with_llm()` in `core/services/llm_service.py` sends a few-shot prompt containing:

- the reader type
- the top 3 genres and top 3 authors
- a general era (classic if the average publication year is before 1980, modern otherwise)
- the top self-reported moods, for StoryGraph uploads

The model must return JSON with a `vibe_phrases` list holding one lowercase sentence of 8-18 words in British English, with no titles, author names or genre names. The prompt includes good and bad examples. Only the first phrase is kept.

### Caching and Failure

`attach_reading_vibe()` in `core/services/dna/vibe.py` reuses the stored vibe when the library fingerprint matches `vibe_data_hash` and a vibe exists. Anonymous visitors have no profile to cache against, so their vibe is always generated fresh.

If no key is configured, every model fails, or the response is malformed, the vibe is empty and the failure is tracked in PostHog. The hash is left unset in that case, so the next upload tries again rather than caching the failure. The dashboard handles a missing vibe without complaint.

---

## 10. The Percentile Engine

The dashboard shows lines like "Your average book length is longer than 73% of other Bibliotype readers". The logic lives in `core/percentile_engine.py`.

### Distributions

Rather than scanning every user per request, a singleton `AggregateAnalytics` row holds histograms as JSON bucket counts:

| Metric | Bucket size |
|---|---|
| Average book length | 50 pages |
| Average publication year | 10 years |
| Total books read | 25 books |
| Average books per year | 5 books |

`update_analytics_from_stats()` runs on every DNA generation under `select_for_update`, so concurrent workers can't lose updates. On a re-upload, the user's previous buckets are subtracted before the new ones are added, and the profile total only grows on a first upload. Averages of 0 mean "no data" and are left out.

### Calculation

```
percentile = (users_in_lower_buckets + users_in_same_bucket / 2) / total_other_users * 100
```

The half-bucket term assumes users are spread evenly within a bucket. For publication year the comparison is flipped, so reading older books scores higher. Percentiles need at least 10 other users; below that the dashboard shows a "not enough data yet" message. The value stored at upload time is a fallback: the dashboard recalculates fresh percentiles when it renders (cached for 10 minutes), so they never go stale.

---

## 11. Top Books Scoring

Each user's top 5 books come from a composite score in `core/services/top_books_service.py`:

| Component | Score |
|---|---|
| 5-star rating | +100 |
| 4-star rating | +80 |
| 1-3 star rating | rating x 15 (15, 30 or 45) |
| Review sentiment | VADER compound score (-1 to +1) x 30, for reviews over 15 characters |
| No rating and no review | +10 |

A 5-star book with a glowing review can reach 130; a scathing review costs up to 30. The top 5 are flagged `is_top_book=True` with positions 1-5.

---

## 12. The Recommendation Engine

`core/services/recommendation_service.py` is a pipeline of functions with two public entry points: `get_recommendations_for_user` and `get_recommendations_for_anonymous`. Both collect candidates, score them, filter for diversity and attach explanations.

### Candidate Sources

1. **Similar registered users**: up to 30 users with similarity of at least 0.15 ([section 13](#13-user-similarity)). From each, books that are top books or rated 4+ are collected. Each book's weight is the similarity score, times 1.5 if it is one of that reader's top books. Anonymous visitors are only matched against public profiles.
2. **Anonymised profiles**: a cached sample of up to 100 `AnonymizedReadingProfile` rows. Profiles above the 0.15 threshold contribute their top books at a 0.8 discount, reflecting lower confidence.
3. **Fallbacks**: books by the user's favourite authors that aren't already saturated (weight 0.4), well-rated books from their top 3 genres (0.3), and as a last resort globally popular books, one per author (0.2).

### Scoring

```
final_score = sqrt(total_weight)
            + ln(recommender_count + 1) * 0.1
            + max(0, avg_rating - 3.5) * 0.15
            + genre_alignment * 0.3
            + recency_factor * 0.1
            + currently_reading_boost * 0.5
```

- **Square root of accumulated weight** gives diminishing returns: two lukewarm matches don't outweigh one strong one, and plain popularity can't dominate.
- **Log of recommender count**: going from 1 to 2 recommenders helps more than 9 to 10.
- **Quality**: books above 3.5 stars get a small bonus.
- **Genre alignment** (0-1): the book's axis-resolved genres summed against the user's normalised genre weights. A book with no genres scores 0.3.
- **Recency**: 0.15 for books up to 3 years old, 0.10 up to 10, 0.05 up to 20, nothing after. Classics aren't penalised; they just don't get the boost.
- **Currently reading** (0-0.15): a nudge towards authors and genres the user is reading right now.

### Filters

Before scoring, a candidate is dropped if the user has read it, rated it 2 stars or below, already has 3+ books from its series (series are guessed from the first significant words of the title), or its average rating is below 3.5. If the user has read 4+ books by the author, it needs at least 4.3 stars.

After ranking, a diversity pass allows at most 3 books per genre and 2 per author once half the list is filled. A candidate scoring at least 80% of the top score bypasses these limits.

### Explanations and Confidence

Each recommendation carries explanation snippets: shared books with the recommending reader, a genre match (when alignment is above 0.6), "loved by N similar readers" (3+ recommenders) and a high average rating (4.2+). Public profiles get third-person versions.

A separate confidence value, shown as a percentage badge, is `min(max_similarity + ln(recommender_count + 1) * 0.1, 1.0)`.

Recommendations for logged-in users are generated by `generate_recommendations_task` after each DNA save and stored on the profile. Anonymous recommendations are computed when the dashboard loads. Both are cached for 15 minutes.

---

## 13. User Similarity

`core/services/user_similarity_service.py` compares two readers with seven components.

### Components

| Component | Weight | How |
|---|---|---|
| Shared book correlation | up to 0.35 | Pearson correlation of ratings on shared books, mapped to 0-1. Needs 5+ shared rated books; the weight scales with `min(shared_rated / 20, 1)`, so small samples count for little. |
| Book overlap (Jaccard) | 0.15, or 0.25 without correlation | Intersection over union of all book IDs. |
| Top books overlap | 0.20 | Shared top books divided by the larger top-book set. Sharing favourites says more than sharing mediocre reads. |
| Genre similarity | 0.15 | Cosine similarity of genre vectors, each book weighted by its rating (3 if unrated). |
| Author similarity | 0.15 | Cosine similarity of author vectors, weighted the same way. |
| Rating pattern | 0.08 | Cosine similarity of rating distributions: harsh raters match harsh raters. |
| Reading era | 0.07 | Rating-weighted decade distributions, compared as `1 - Manhattan distance / 2`. |

The weights are renormalised to sum to 1, so a pair without enough shared rated books is judged on the other six. Rating pattern and era fall back to a neutral 0.5 when either reader lacks the data.

Anonymised profiles store less, so they use a simpler formula (`calculate_similarity_with_anonymized`): genre 0.30, author 0.25, top books 0.25, rating distribution 0.20.

### Match Labels

| Score | Label |
|---|---|
| 0.80+ | Literary twin |
| 0.65-0.79 | Kindred reader |
| 0.50-0.64 | Some shared tastes |
| 0.35-0.49 | Some overlap |
| 0.20-0.34 | Different preferences |
| Below 0.20 | Opposite tastes |

The same scoring powers the compare page (`/compare/<usernames>/`, `compare_readers`), which shows pairwise similarity for 2-6 public readers.

### Performance

- **Pre-built contexts**: each reader's book IDs, ratings, genre and author weights and decade distribution are built once into a flat dictionary, so comparisons make no queries.
- **Bulk loading**: `_bulk_build_user_contexts(user_ids)` loads every candidate's books in one query and their genres in a second. An anonymous session goes through `build_session_context` into the same shape, so `find_similar_users` scores both with one formula.
- **Candidate selection**: only users with DNA who allow it (`visible_in_recommendations`) are eligible. Candidates are ordered by shared-book count and capped at 500. If that yields fewer than 60, up to 200 more eligible users are added so small libraries still get matches.

---

## 14. Anonymous vs Authenticated Flows

Anonymous visitors get the full dashboard without signing up, but their data is temporary.

| Aspect | Authenticated | Anonymous |
|---|---|---|
| DNA | `UserProfile.dna_data` (persistent) | `AnonymousUserSession.dna_data` and the session (7-day expiry) |
| Library | `UserBook` rows with ratings, reviews and dates | Book IDs in `AnonymousUserSession.books_data` |
| Top books | `UserBook.is_top_book` and `top_book_position` | IDs in `AnonymousUserSession.top_books_data` |
| Recommendations | Generated async, stored in `recommendations_data` | Generated when the dashboard loads |
| Vibe | Reused while the library is unchanged | Always regenerated |

### Claiming on Signup

If a visitor signs up while their DNA task is still running, `claim_anonymous_dna_task` (`core/tasks/dna.py`) waits for it, retrying every 10 seconds up to 90 times. It fails closed: the caller must pass the pre-login session key, and it must match the `task_owner_{task_id}` entry stored at upload, otherwise the claim is rejected. It reads the result from the `dna_result_{task_id}` cache entry, falling back to `AsyncResult`.

If the DNA is already in the session, signup calls `claim_dna` directly. Either way, `claim_dna`:

1. Creates `UserBook` rows from the anonymous session's book IDs and recalculates top books.
2. Saves the DNA to the profile, which clears `pending_dna_task_id` and dispatches recommendations.
3. Deletes the `AnonymousUserSession`, so the nightly job doesn't turn it into a shared profile.

### Logging In

`login()` rotates the session key, so `login_view` captures the old key first. If the session holds DNA and the account has none, it is claimed the same way.

---

## 15. The Anonymisation Pipeline

Anonymous sessions expire after 7 days. Instead of being deleted outright, they are distilled into permanent `AnonymizedReadingProfile` rows that feed the recommendation engine.

**Kept**: total books, reader type, genre and author distributions, average rating, average book length, average publication year, mainstream score, genre diversity count and top book IDs.

**Discarded**: the session key, IP address and user agent, read dates, review text and the full DNA dictionary.

Sessions with fewer than 10 books are skipped, since their patterns are too thin to help.

`anonymize_expired_sessions_task` runs daily at 02:00 UTC via Celery Beat. It processes sessions past `expires_at` that haven't been anonymised, marks them, and deletes anonymised sessions more than 30 days past expiry.

---

## 16. Caching

### Redis

| Key | TTL | Purpose |
|---|---|---|
| `dna_result_{task_id}` | 1 hour | Anonymous DNA result, bridging task completion and the session |
| `session_key_{task_id}`, `task_owner_{task_id}` | 1 hour | Bind a task to the session that started it |
| `dna_task_inflight_{user_id}` | 30 min | Blocks a second concurrent upload |
| `user_recommendations_{user_id}` | 15 min | Recommendations for a user |
| `anon_recommendations_{hashed_session_key}` | 15 min | Recommendations for an anonymous session |
| `similar_users_{user_id}` | 30 min | Similarity results |
| `anon_profiles_sample` | 1 hour | Sampled anonymised profiles |
| `recommendations_pool_count` | 1 hour | Size of the eligible reader pool |
| `community_means`, `fresh_pct_*` | 10 min | Community averages and display-time percentiles |
| `google_books_quota_cooldown` | 1 hour | Google Books circuit breaker |

The full registry, including sentinel keys, is in [`.claude/rules/caching.md`](../.claude/rules/caching.md).

### Database

| Field | Model | Invalidation |
|---|---|---|
| `dna_data` | `UserProfile` | Overwritten on re-upload |
| `reading_vibe`, `vibe_data_hash` | `UserProfile` | Regenerated only when the library fingerprint changes |
| `recommendations_data`, `recommendations_generated_at` | `UserProfile` | Cleared by `_save_dna_to_profile()`, refilled by the async task |

### Graceful Degradation

Every cache call goes through `safe_cache_get()`, `safe_cache_set()` and friends in `core/cache_utils.py`. They catch any exception, log a warning, report it to PostHog and return the default. If Redis goes down, the app keeps working and simply recomputes.

---

## 17. Analytics and Observability

Events go to PostHog (EU instance) from views and tasks through `core/analytics/events.py`.

- **Naming**: snake_case, e.g. `file_upload_started`, `dna_generation_completed`, `user_signed_up` (with a source such as `with_task_claim` or `with_session_dna`), `anonymous_dna_claimed`, `recommendations_generated`, `vibe_generation_failed`, `redis_cache_error`.
- **Identity**: logged-in users are identified by user ID. Anonymous visitors are identified by their browser's PostHog ID when an upload sends one, which ties server events to the visit's referrer, and otherwise by a hash of their session key, never the key itself, because it is a bearer credential. Events from management commands and scripts carry `is_bulk: true`. Background errors use `"system"`.
- **Privacy**: every event carries an `environment` property. Error messages are truncated to 500 characters and scrubbed of anything that looks like a key, password, secret or token.
- **Pageviews** are captured client-side by the PostHog snippet in `base.html`. `PostHogExceptionMiddleware` reports unhandled exceptions, in production only.

---

## 18. The Frontend

Bibliotype is server-rendered Django templates with a neobrutalist look: bold borders, flat colours and hard offset shadows.

### Design System

- **Borders**: 2px solid in the text colour, no rounded corners.
- **Shadows**: a 4px offset `shadow-neo`. Buttons press down rather than lift: hover shrinks the shadow halfway and click removes it.
- **Font**: VT323, self-hosted and set as `--font-sans`.
- **Colours**: flat, saturated brand colours (yellow, cyan, pink, purple, green, orange) defined in the Tailwind `@theme` block in `tailwind/input.css`.

### The Dashboard

The dashboard is a stack of cards built from partials in `core/templates/core/partials/dna/`: the vibe banner, reader type and top traits, key stats, comparative analytics against the community, fiction/nonfiction split, most niche read and the mainstream gauge, books per year, top genres and authors, review analysis, controversial ratings, currently reading, and recommendations. While enrichment is still running, an enrichment banner shows progress and the genre cards render from the poll-time recompute.

Profiles can be made public and shared, and share cards can be downloaded as images.

### JavaScript

There is no JavaScript build step. Alpine.js handles state and interaction (upload drag-and-drop, modals, polling, username editing) and Chart.js draws the charts; both load from a CDN. Scripts are inline in templates. This is deliberate: the app is server-rendered with small amounts of interactivity, not a single-page app.

See [`.claude/rules/ui-and-styling.md`](../.claude/rules/ui-and-styling.md) for component patterns.

---

## 19. Infrastructure and Deployment

### Local Development

`docker-compose.local.yml` runs four services: PostgreSQL 15, Redis 7, the Django dev server (with the Tailwind watcher) and a Celery worker, with the source mounted for live reload. See the README for commands. The compiled `static/dist/output.css` is gitignored; the Dockerfile builds it with `pnpm run build`.

### Production

`docker-compose.prod.yml` runs the same four services on a DigitalOcean droplet:

- **PostgreSQL and Redis** on the internal network only. Redis is capped at 100MB.
- **Web**: Gunicorn with one `gthread` worker and 4 threads, bound to `127.0.0.1:8000` behind Nginx (SSL via Certbot).
- **Worker**: the same image running Celery with embedded Beat (`-B`), consuming the `celery`, `enrichment` and `enrichment_bulk` queues.
- **Static files**: collected into `./staticfiles`, shared with Nginx.

`docker-entrypoint.sh` waits for PostgreSQL and runs migrations (the worker waits until the schema is fully migrated). In production it also runs `collectstatic` and fixes ownership for Nginx.

The droplet is provisioned with Terraform and cloud-init; see [`infra/README.md`](../infra/README.md). Host hardening is in [`docs/runbooks/vps-hardening.md`](runbooks/vps-hardening.md), and capacity planning in [`docs/SCALING.md`](SCALING.md).

### Settings

There is one settings file, `bibliotype/settings.py`, driven by environment variables:

- `DEBUG` defaults to False. The app refuses to boot with `DEBUG=True` unless `DJANGO_ENV` is `development`, `test` or `ci`.
- `DJANGO_ENV=production` requires a Turnstile CAPTCHA secret, enables hashed static filenames, and tags PostHog events as production.
- When `DEBUG` is off, HTTPS redirects, secure cookies and HSTS are enabled.
- `DATABASE_URL` selects the database via `dj-database-url`.
- `ENABLE_SILK` turns on Silk profiling for local use.

See `.env.example` for the full list.

### CI/CD

GitHub Actions (`django-tests.yml`) runs the test suite in Docker on every pull request and push to `main`.

When that run succeeds on a push to `main`, `deploy.yml` builds the image for the tested commit, pushes it to Docker Hub, and deploys over SSH. The deploy resets the server checkout to that commit and runs `docker compose -f docker-compose.prod.yml up -d`, which recreates only the services whose config changed (web and worker). It deliberately avoids `--force-recreate`, because recreating Redis would drop queued tasks. A commit older than the one already live is skipped.

---

## 20. Testing

Tests live in `core/tests/` and run with `python manage.py test`.

- **Pipeline tests** (end-to-end uploads, signup and claim flows) extend `PipelineTestCase` in `core/tests/base.py`, a `TransactionTestCase`, because they run Celery tasks eagerly and need real transactions.
- **Celery**: `@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)` runs tasks synchronously.
- **Cache**: a `LocMemCache` override replaces Redis.
- **External services** are always mocked: the LLM chain, Open Library, Google Books and background dispatch. Tests stay fast, deterministic and free of API keys.
- **Test data** is created with the ORM in `setUp()`, with no factory libraries.

Notable suites: `test_genre_canonicalization.py` (aliases, exclusion guards and the classification matrix), `test_integration.py` (Open Library and Google Books merging, inline enrichment and the budget fallback), `test_recommendations.py`, `test_percentile_engine.py` and `test_views_e2e.py`.

`ForceDisconnectTestRunner` in `bibliotype/runner.py` works around PostgreSQL refusing to drop a database with open connections: it closes Django's connections repeatedly, then terminates any stragglers with `pg_terminate_backend` before teardown.
