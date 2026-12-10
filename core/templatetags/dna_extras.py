"""
Custom template filters for the DNA dashboard.

reader_color — maps a reader type name to its brand colour token so templates
can look up per-type colours without hard-coding class names that Tailwind's
scanner can't detect from Python data.
"""

from django import template

from core.dna_constants import READER_TYPE_COLORS
from core.services.dna.utils import _sanitize_review_text

register = template.Library()


@register.filter
def reader_color(reader_type_name):
    """Return the brand colour token (e.g. "purple", "yellow") for a reader type.

    Falls back to "purple" for unknown or legacy type names so old stored
    profiles always get a valid class rather than a broken CSS variable.

    Legacy mapping:
      "Classic Collector" → "orange"  (same as the renamed "Classics Collector")
      "Poetry Pilgrim"    → "pink"    (predecessor to "Sonnet Slinger")
    Any other unknown name → "purple"

    Usage in templates:
        {% load dna_extras %}
        <div class="pixel-banner reader-banner--{{ dna.reader_type|reader_color }}">
    """
    if not reader_type_name:
        return "purple"
    return READER_TYPE_COLORS.get(reader_type_name, "purple")


@register.filter
def strip_review_html(text):
    """Strip HTML from review text (Goodreads exports embed <br/> etc.).

    New DNA is sanitized at ingestion (_sanitize_review_text), but DNA stored
    before that fix still carries raw tags — this cleans those at render time.
    <br> variants become newlines so |linebreaksbr can restore the paragraphs.
    """
    if not isinstance(text, str):
        return text
    return _sanitize_review_text(text)


@register.filter
def split_pcts(split):
    """Return (fiction_pct, nonfiction_pct) for a fiction/nonfiction split, summing to 100.

    Rounds half-up like JS Math.round so the server render matches the live
    poller in charts_scripts.html (Django's widthratio rounds half-to-even).
    """
    fiction = split.get("fiction_count") or 0
    total = fiction + (split.get("nonfiction_count") or 0)
    if not total:
        return (0, 0)
    fiction_pct = int(fiction / total * 100 + 0.5)
    return (fiction_pct, 100 - fiction_pct)


@register.filter
def chart_fields(dna):
    """Only the DNA keys charts_scripts.html reads, so json_script doesn't publish the whole dict."""
    return {key: dna.get(key) for key in ("top_genres", "top_authors", "fiction_nonfiction_split")}


@register.filter
def timeline_bars(stats_by_year, max_height=16):
    """Bar heights (px) for the share card's reading timeline, scaled to the busiest year.

    A fixed px-per-book scale flattened every year with 16+ books into the same
    full-height bar, so most readers saw a solid block.
    """
    counts = [year.get("count") or 0 for year in stats_by_year or []]
    peak = max(counts, default=0)
    if not peak:
        return []
    return [
        {"year": year.get("year"), "height": max(2, round(count / peak * max_height))}
        for year, count in zip(stats_by_year, counts)
    ]


@register.filter
def average_rating_label(dna):
    """Short label for the community average a user's ratings are compared against.

    Goodreads exports carry Goodreads' own average rating, so name it. StoryGraph
    exports have no average column; the value is borrowed from enrichment, so the
    label stays neutral. Legacy DNA without csv_source predates StoryGraph support.
    """
    source = (dna or {}).get("csv_source") or "goodreads"
    return "Goodreads" if source == "goodreads" else "Average"
