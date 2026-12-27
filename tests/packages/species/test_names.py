"""Tests for species.names.normalize_scientific_name (GBIF <-> IUCN join key)."""

import pytest

from species.names import normalize_scientific_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # IUCN side: already a bare binomial
        ("Lamna nasus", "lamna nasus"),
        ("  Lamna   nasus ", "lamna nasus"),
        # GBIF side: authorship after the binomial
        ("Parus major Linnaeus, 1758", "parus major"),
        ("Abies alba Mill.", "abies alba"),
        # authorship and subgenus in parentheses
        ("Erinaceus europaeus (Linnaeus, 1758)", "erinaceus europaeus"),
        ("Bombus (Bombus) terrestris (Linnaeus, 1758)", "bombus terrestris"),
        # below species level: counted as the species
        ("Parus major major Linnaeus, 1758", "parus major"),
        ("Rosa canina var. dumalis", "rosa canina"),
        ("Canis lupus subsp. italicus", "canis lupus"),
        # hyphenated epithet, hybrid sign
        ("Abies ×borisii-regis Mattf.", "abies borisii-regis"),
        ("× Cupressocyparis leylandii", "cupressocyparis leylandii"),
    ],
)
def test_names_are_reduced_to_their_lowercase_binomial(raw, expected):
    assert normalize_scientific_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "Passeriformes",  # order
        "Parus Linnaeus, 1758",  # genus + author: the capital gives the author away
        "Rosa L.",
        "Rosa de Candolle",  # author particle, not an epithet
        "Parus sp.",
        "Parus sp",
        "Parus cf. major",
        "BOLD:AAA1234",  # barcode cluster
        "SH1234567.08FU",
        "Parus 1758",
        "(Linnaeus, 1758)",
    ],
)
def test_names_above_species_level_are_rejected(raw):
    assert normalize_scientific_name(raw) is None


def test_gbif_and_iucn_spellings_of_a_species_meet():
    gbif = normalize_scientific_name("Lutra lutra (Linnaeus, 1758)")
    iucn = normalize_scientific_name("Lutra lutra")
    assert gbif == iucn == "lutra lutra"
