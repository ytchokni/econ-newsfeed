"""OpenAlex author names are listed only when the byline lacks them."""
import pytest

from backend.database.identity import names_beyond_byline


def _byline(*names):
    return [dict(zip(("first_name", "last_name"), n)) for n in names]


@pytest.mark.parametrize("author, openalex", [
    (("Jörg", "Schröder"), "Joerg Schroeder"),
    (("Simon", "Wren-Lewis"), "Simon Wren\u2010Lewis"),
    (("Jane", "Doe"), "Doe Jane"),
    (("Richard", "Sias"), "Richard W. Sias"),
    (("R.", "Levine"), "Ross Levine"),
    (("Marcos", "Angrisani"), "Marco Angrisani"),
    (("Karthik", "Rajkumar"), "Rajkumar K K"),
])
def test_same_person_is_not_repeated(author, openalex):
    assert names_beyond_byline(_byline(author, ("Ana", "Third")), [openalex, "Ana Third"]) == []


def test_someone_new_is_kept_in_order():
    assert names_beyond_byline(_byline(("Jane", "Doe")), ["Ana Third", "Jane Doe", "Bo Fourth"]) == [0, 2]


def test_two_people_with_one_surname_stay_apart():
    # Jane matched herself, so John Doe is not a misspelling of her.
    assert names_beyond_byline(_byline(("Jane", "Doeringer")), ["Jane Doeringer", "Karl Doeringer"]) == [1]


def test_long_lists_compare_the_same():
    byline = _byline(*[(f"First{chr(97 + i % 26)}", f"Last{chr(97 + i // 26)}{chr(97 + i % 26)}") for i in range(80)],
                     ("Jörg", "Schröder"))
    assert names_beyond_byline(byline, ["Joerg Schroeder", "Ana Third"]) == [1]
