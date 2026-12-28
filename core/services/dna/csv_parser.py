import math

import pandas as pd

from .utils import _isbn_to_isbn13

# Goodreads column names serve as the internal canonical schema.
# All CSV sources are normalized to these names so downstream code
# (calculate_full_dna, assign_reader_type, save_anonymous_session_data)
# works identically regardless of source.
STORYGRAPH_TO_GOODREADS = {
    "Authors": "Author",
    "Read Status": "Exclusive Shelf",
    "Star Rating": "My Rating",
    "Last Date Read": "Date Read",
    "Review": "My Review",
    "ISBN/UID": "ISBN13",
    "Format": "Binding",
}

# Columns the pipeline reads unconditionally; everything else is optional.
GOODREADS_REQUIRED_COLUMNS = ("Title", "Author", "Exclusive Shelf")
STORYGRAPH_REQUIRED_COLUMNS = ("Title", "Authors", "Read Status", "Star Rating")

# Text columns from either export. Without an explicit dtype pandas infers
# float64 for a column that is entirely blank or numeric: later .str access
# raises AttributeError, and all-digit ISBNs become "9780306406157.0" or lose
# their leading zero. Blank cells still come through as NaN.
TEXT_COLUMNS = (
    "Title",
    "Author",
    "Authors",
    "Exclusive Shelf",
    "Read Status",
    "My Review",
    "Review",
    "Bookshelves",
    "Tags",
    "Moods",
    "Pace",
    "Publisher",
    "ISBN/UID",
    "ISBN13",
)


def read_export_csv(source, **kwargs):
    """pd.read_csv for a Goodreads/StoryGraph export, with text columns always read as strings."""
    return pd.read_csv(source, dtype={col: str for col in TEXT_COLUMNS}, **kwargs)


def drop_unidentified_rows(df):
    """Drop rows with no title or no author.

    The book sync can't store them, and a file made only of them would otherwise
    sync nothing and then clear the reader's existing library as stale.
    """
    has_title, has_author = (df[col].fillna("").str.strip().ne("") for col in ("Title", "Author"))
    return df[has_title & has_author].copy()


class CSVValidationError(ValueError):
    """A problem with the uploaded CSV whose message is safe to show the user."""


def validate_csv_columns(columns):
    """Return "goodreads" or "storygraph", or raise CSVValidationError naming the missing columns."""
    columns = set(columns)
    is_storygraph = "Exclusive Shelf" not in columns and ("Read Status" in columns or "Authors" in columns)
    required = STORYGRAPH_REQUIRED_COLUMNS if is_storygraph else GOODREADS_REQUIRED_COLUMNS
    missing = [col for col in required if col not in columns]
    if missing:
        names = ", ".join(f'"{col}"' for col in missing)
        noun = "column" if len(missing) == 1 else "columns"
        raise CSVValidationError(
            f"Your CSV is missing the {names} {noun}. Please upload an unedited Goodreads or StoryGraph export."
        )
    return "storygraph" if is_storygraph else "goodreads"


def _detect_and_normalize_csv(df):
    """Detect CSV source (Goodreads vs StoryGraph) and normalize columns to Goodreads schema.

    Always normalizes ISBN13 column to 13-digit ISBNs so cross-platform dedup
    works (Goodreads exports use ISBN-10s, StoryGraph uses ISBN-13s).
    """
    if validate_csv_columns(df.columns) == "goodreads":
        if "ISBN13" in df.columns:
            df["ISBN13"] = df["ISBN13"].apply(lambda x: _isbn_to_isbn13(x) if pd.notna(x) else pd.NA)
        return df, "goodreads"
    else:
        df = df.rename(columns=STORYGRAPH_TO_GOODREADS)
        # Multi-author: take first author from comma-separated list
        # StoryGraph uses "First Last" format (not "Last, First"), so comma = author separator
        df["Author"] = df["Author"].str.split(",").str[0].str.strip()
        # Float ratings -> int using round-half-up (not banker's rounding)
        # 4.5 -> 5, 3.5 -> 4, 0.5 -> 1 (preserves user intent for half-star ratings)
        ratings = pd.to_numeric(df["My Rating"], errors="coerce")
        df["My Rating"] = ratings.apply(lambda x: int(math.floor(x + 0.5)) if pd.notna(x) else pd.NA).astype("Int64")
        # Validate ISBN: keep digits (and X for ISBN-10 check digit), length must be 10 or 13.
        # StoryGraph ISBN/UID may contain non-ISBN internal identifiers (rejected by helper).
        # ISBN-10 inputs are upgraded to ISBN-13 for cross-platform dedup with Goodreads.
        if "ISBN13" in df.columns:
            df["ISBN13"] = df["ISBN13"].apply(lambda x: _isbn_to_isbn13(x) if pd.notna(x) else pd.NA)
        # Add missing columns as NaN
        for col in ["Number of Pages", "Original Publication Year", "Average Rating"]:
            if col not in df.columns:
                df[col] = pd.NA
        return df, "storygraph"


def _coerce_columns(temp_df):
    """Coerce numeric/date/review columns in place, adding any the export omitted."""
    # Numeric columns: coerce if present, otherwise add as NaN.
    # Goodreads exports may omit columns when the user has no data in them.
    for col in ["My Rating", "Number of Pages", "Average Rating"]:
        if col in temp_df.columns:
            temp_df[col] = pd.to_numeric(temp_df[col], errors="coerce")
        else:
            temp_df[col] = pd.NA

    if "Date Read" in temp_df.columns:
        temp_df["Date Read"] = pd.to_datetime(temp_df["Date Read"], errors="coerce")
    else:
        temp_df["Date Read"] = pd.NaT

    if "Original Publication Year" in temp_df.columns:
        temp_df["Original Publication Year"] = pd.to_numeric(temp_df["Original Publication Year"], errors="coerce")
    else:
        temp_df["Original Publication Year"] = None

    if "My Review" in temp_df.columns:
        temp_df.loc[:, "My Review"] = temp_df["My Review"].fillna("")
    else:
        temp_df["My Review"] = ""
