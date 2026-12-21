"""Duplicates found on researcher 2's page (21 Dec 2026): one paper saved
twice under two spellings of its title, and one co-author saved twice under
two splits of the same full name."""
import pytest

from backend.enrichment.paper_merge import _compatible_identity, spelling_variant_title
from backend.pipeline.paper_saver import same_paper_author


@pytest.mark.parametrize("a, b", [
    # 260159 / 11418
    ("Does Information about Legal Migratio Pathways Reduce Irregular Migration Aspirations?",
     "Does Information about Legal Migration Pathways Reduce Irregular Migration Aspirations?"),
    ("Scarcity and consumers' credit choices", "Scarcity and Consumers' Credit Choice"),
    ("Give Me a Pass: Flexible Credit for Entrepreneurs in Colombia",
     "Give Me a Pass: Flexible Credit for Entreprenuers in Colombia"),
    ("Growth Processes of Italian Manufacturing Firms", "Growth Processess of Italian Manufacturing Firms"),
    ("Latin America in the rearview mirror", "Latin America in the Rear View Mirror"),
    ("The digitalisation of China's agriculture: Status quo and economic implications",
     "The digitalization of China's agriculture: Status quo and economic implications"),
])
def test_spellings_of_one_title(a, b):
    assert spelling_variant_title(a, b)


@pytest.mark.parametrize("a, b", [
    ("Why Coordination is Possible in Large Networks of Firms",
     "Why Coordination is Impossible in Large Networks of Firms"),
    ("Typical Patterns of Household Saving in Rich Countries",
     "Atypical Patterns of Household Saving in Rich Countries"),
    ("Wage Growth and Inflation in the Euro Area", "Wage Growth and Deflation in the Euro Area"),
    ("Monetary Policy Report Part 1 of the Series", "Monetary Policy Report Part 2 of the Series"),
    ("Monetary Policy in 2019", "Monetary Policy in 2020"),
    # A retitled paper is not a spelling: it needs review (135 / 11548).
    ("Dealing with Censored Earnings in Register Data", "Dealing with income censoring in register data"),
    # Typos only in long titles.
    ("Firm Wages", "Farm Wages"),
])
def test_different_titles(a, b):
    assert not spelling_variant_title(a, b)


def test_spelling_variants_merge_only_with_the_same_authors():
    a = {"title": "Does Information about Legal Migratio Pathways Reduce Irregular Migration Aspirations?",
         "doi": None, "openalex_id": None}
    b = {"title": "Does Information about Legal Migration Pathways Reduce Irregular Migration Aspirations?",
         "doi": "10.2139/ssrn.5353691", "openalex_id": "W4412942091"}
    assert _compatible_identity({**a, "author_ids": [2, 136, 137]}, {**b, "author_ids": [2, 136, 137]})
    assert not _compatible_identity({**a, "author_ids": [2, 136]}, {**b, "author_ids": [2, 137]})


def test_one_full_name_split_in_two_places_is_one_author():
    # 140 "Mame Mor Anta" Syll and 6859 "Mame Mor" "Anta Syll" on paper 11418
    assert same_paper_author("Mame Mor Anta", "Syll", "Mame Mor", "Anta Syll")
    assert same_paper_author("Maliha", "Noshin Khan", "Maliha Noshin", "Khan")
    assert same_paper_author("Steven L.", "Fullerton", "Steven", "L. Fullerton")
    # Short names are left to the usual rules.
    assert not same_paper_author("Li", "Na", "Lin", "A")
