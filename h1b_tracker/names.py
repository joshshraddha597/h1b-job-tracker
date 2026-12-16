"""Company-name normalisation and job-board slug guessing."""
from __future__ import annotations

import re
import unicodedata

# Legal suffixes and filler words that never appear in a careers-board slug.
_SUFFIXES = {
    "inc", "incorporated", "llc", "l l c", "llp", "lp", "ltd", "limited", "corp",
    "corporation", "co", "company", "plc", "pc", "pllc", "pa", "gmbh", "ag", "sa",
    "bv", "nv", "pvt", "private", "pte", "the", "usa", "us", "america", "na",
    "dba", "holdings", "holding", "group",
}
# Words worth trying to drop when guessing slugs ("Acme Technologies" -> "acme").
_SOFT_WORDS = {
    "technologies", "technology", "tech", "software", "systems", "solutions",
    "labs", "lab", "services", "consulting", "global", "international", "ai",
    "health", "inc", "io", "hq", "app", "apps", "platforms", "networks", "data",
}


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def tokens(name: str) -> list[str]:
    """Lower-case word tokens with punctuation and legal suffixes removed."""
    text = _ascii(name or "").lower().replace("&", " and ")
    text = re.sub(r"\bl\.?\s?l\.?\s?c\b\.?", " llc ", text)
    text = re.sub(r"\bl\.?\s?l\.?\s?p\b\.?", " llp ", text)
    text = re.sub(r"\bl\.\s?p\b\.?", " lp ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = text.split()
    # Strip legal suffixes only from the end, so "The Home Depot" keeps "home depot".
    while words and words[-1] in _SUFFIXES:
        words.pop()
    if words and words[0] == "the":
        words.pop(0)
    return words


def normalize(name: str) -> str:
    """Stable key used to merge spelling variants of the same employer."""
    return " ".join(tokens(name))


def display_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip())


def slug_candidates(name: str, extra_names: tuple[str, ...] = ()) -> list[str]:
    """Most-likely-first guesses for an employer's board slug on hosted ATSes."""
    out: list[str] = []

    def add(slug: str) -> None:
        if slug and len(slug) >= 2 and slug not in out:
            out.append(slug)

    for raw in (name, *extra_names):
        words = [w for w in tokens(raw) if w != "and"]
        if not words:
            continue
        add("".join(words))
        add("-".join(words))
        core = [w for w in words if w not in _SOFT_WORDS] or words
        add("".join(core))
        add("-".join(core))
    return out
