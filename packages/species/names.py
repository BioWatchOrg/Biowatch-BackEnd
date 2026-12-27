"""Pure normalization of scientific names: the GBIF <-> IUCN join key.

No I/O, no DB. GBIF stores `scientificName` with its authorship
("Parus major Linnaeus, 1758"), the IUCN Red List stores the bare binomial
("Parus major"): both sides go through `normalize_scientific_name` and are
compared on its result.
"""

import re

_PARENTHESIZED = re.compile(r"\([^)]*\)")

# Lowercase words that can follow a genus without being a species epithet:
# author particles ("Rosa de Candolle") and open nomenclature ("Parus sp").
_NOT_AN_EPITHET = frozenset(
    {"de", "del", "den", "der", "des", "di", "du", "da", "la", "le", "van", "von"}
    | {"ex", "et", "sp", "spp", "cf", "aff"}
)


def _is_word(token: str) -> bool:
    """Letters only, hyphens allowed inside ("borisii-regis")."""
    return token.replace("-", "").isalpha() and not token.startswith("-")


def normalize_scientific_name(raw: str | None) -> str | None:
    """
    Reduce a scientific name to its lowercase binomial ("genus epithet").

    Returns None when the name is not identified at species level or below
    (genus, family, "Parus sp.", a BOLD barcode...): such a record is not a
    species and must not be counted as one.

    - parenthesized parts are dropped: authorship "(Linnaeus, 1758)" and
      subgenus "Bombus (Bombus) terrestris";
    - whatever follows the epithet is dropped: authorship, and the
      infraspecific part ("Parus major major", "Rosa canina var. dumalis"),
      so a subspecies counts as its species;
    - the hybrid sign "×" is ignored.

    The epithet is recognized by its case (always lowercase, while an author
    name starts with a capital): "Parus Linnaeus, 1758" is a genus, not a
    species.
    """
    if not raw:
        return None
    tokens = _PARENTHESIZED.sub(" ", raw).replace("×", " ").split()
    if len(tokens) < 2:
        return None
    genus, epithet = tokens[0], tokens[1]
    if not _is_word(genus) or not _is_word(epithet):
        return None
    if not epithet.islower() or epithet in _NOT_AN_EPITHET:
        return None
    return f"{genus.lower()} {epithet}"
