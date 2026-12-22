"""backend.name_split: where a full name splits, from the person's own records."""
import pytest

from backend.name_split import (
    candidate_boundaries,
    given_family_from_crossref,
    given_family_from_html,
    handles_in_text,
    inverted_forms_in_text,
    name_forms_from_openalex,
    resolve_split,
    title_from_html,
)


def split(name, **evidence):
    r = resolve_split(name, **evidence)
    return (r.first, r.last, r.held)


class TestOneSplitOnly:
    """Names with only one possible split are never held and never change."""

    @pytest.mark.parametrize("name, first, last", [
        ("Peter Hull", "Peter", "Hull"),
        ("Linde Kattenberg", "Linde", "Kattenberg"),
        ("Carlos Pérez-Cavero", "Carlos", "Pérez-Cavero"),
        ("Juan-Andres Castro", "Juan-Andres", "Castro"),
        ("Ludwig van Beethoven", "Ludwig", "van Beethoven"),
        ("Maria de la Cruz", "Maria", "de la Cruz"),
        ("Pieter van der Berg", "Pieter", "van der Berg"),
        ("Enzo Di Giovanni", "Enzo", "Di Giovanni"),
        ("Mo Van de Sompel", "Mo", "Van de Sompel"),
        ("Sabrina Ben Said", "Sabrina", "Ben Said"),
        ("Omar al-Hassan", "Omar", "al-Hassan"),
        ("Guillem Foucault i Llopart", "Guillem", "Foucault i Llopart"),
        ("Margaret G. Kallus", "Margaret G.", "Kallus"),
        ("Yu Fai (Geoffrey) Kam", "Yu Fai (Geoffrey)", "Kam"),
    ])
    def test_unambiguous(self, name, first, last):
        assert split(name) == (first, last, False)

    def test_plain_two_word_names_ignore_evidence(self):
        assert split("Peter Hull", given_family=[("Peter", "Hull")],
                     name_forms=["Hull, Peter"]) == ("Peter", "Hull", False)

    def test_not_a_full_name(self):
        assert resolve_split("Liina") is None


class TestEvidence:
    def test_double_surname_from_crossref(self):
        # Spanish double surname; the string alone splits after "Castro".
        assert split("Juan-Andres Castro Cienfuegos",
                     given_family=[("Juan-Andrés", "Castro Cienfuegos")]) == (
            "Juan-Andres", "Castro Cienfuegos", False)

    def test_double_surname_from_page_title_short_form(self):
        # The page writes the name without the second surname.
        assert split("Juan-Andres Castro Cienfuegos",
                     name_forms=["Juan-Andrés Castro"]) == ("Juan-Andres", "Castro Cienfuegos", False)

    def test_double_surname_from_email_handle(self):
        assert split("Juan-Andres Castro Cienfuegos",
                     handles=["j.castrocienfuegos"]) == ("Juan-Andres", "Castro Cienfuegos", False)
        assert split("Juan Nicolas Herrera La Rotta",
                     handles=["jherreralarotta"]) == ("Juan Nicolas", "Herrera La Rotta", False)

    def test_handle_that_keeps_only_the_last_word_says_nothing(self):
        r = resolve_split("Santiago Varela Seoane", handles=["svseoane"])
        assert r.held and (r.first, r.last) == ("Santiago Varela", "Seoane")

    def test_bin_as_a_given_name_syllable(self):
        assert split("Hwee Bin Koh", given_family=[("Hwee Bin", "Koh")]) == ("Hwee Bin", "Koh", False)
        assert split("Hwee Bin Koh", name_forms=["Koh, Hwee Bin"]) == ("Hwee Bin", "Koh", False)

    def test_surname_with_a_particle_written_surname_last(self):
        # Crossref (weight 2) outweighs one naive inversion in OpenAlex.
        assert split("Andrea Di Giovan Paolo",
                     given_family=[("Andrea", "Di Giovan Paolo")],
                     name_forms=["Andrea Di Giovan Paolo", "Paolo, Andrea Di Giovan"]) == (
            "Andrea", "Di Giovan Paolo", False)

    def test_dutch_compound_surname(self):
        assert split("Simon Donker van Heel", given_family=[("Simon", "Donker van Heel")],
                     name_forms=["Donker van Heel, S.", "Donker van Heel, Simon",
                                 "van Heel, Simon Donker"]) == ("Simon", "Donker van Heel", False)

    def test_compound_surname_with_capital_particle(self):
        assert split("Inés Moreno De Barreda", name_forms=["Moreno de Barreda, Ines"]) == (
            "Inés", "Moreno De Barreda", False)

    def test_given_name_shortened_in_another_form(self):
        assert split("Hans Christian Wika", name_forms=["Hans C. Wika"]) == (
            "Hans Christian", "Wika", False)
        assert split("Anna Costola Pede", name_forms=["Anna Pede"]) == ("Anna Costola", "Pede", False)
        assert split("Victor Hugo Delgado-Barrera", name_forms=["Victor H. Delgado Barrera"]) == (
            "Victor Hugo", "Delgado-Barrera", False)

    def test_mary_jane_smith_keeps_its_split_with_evidence(self):
        assert split("Mary Jane Smith", name_forms=["Mary J. Smith"]) == ("Mary Jane", "Smith", False)

    def test_inverted_form_must_fit_the_given_name(self):
        r = resolve_split("Anna Schulze Tilling", name_forms=["Schulze Tilling, Peter"])
        assert r.held

    def test_other_names_are_ignored(self):
        r = resolve_split("Anna Schulze Tilling", given_family=[("Anna", "Schulze")])
        assert r.held and r.reason == "no evidence for the split"


class TestHeld:
    def test_no_evidence_holds_with_the_default_split(self):
        r = resolve_split("Hwee Bin Koh")
        assert r.held and r.reason == "no evidence for the split"
        assert (r.first, r.last) == ("Hwee", "Bin Koh")
        assert ("Hwee Bin", "Koh") in r.candidates and ("Hwee", "Bin Koh") in r.candidates

    def test_disagreeing_evidence_holds(self):
        r = resolve_split("Andrea Di Giovan Paolo", name_forms=["Paolo, Andrea Di Giovan"],
                          handles=[], given_family=[])
        assert not r.held  # one vote, nothing against it
        r = resolve_split("Devin Bissky Dziadyk",
                          given_family=[("Devin", "Bissky Dziadyk"), ("Devin Bissky", "Dziadyk")])
        assert r.held and r.reason == "evidence disagrees"

    def test_a_narrow_lead_still_holds(self):
        # 3 votes to 2: the records disagree, a reviewer decides.
        r = resolve_split("Devin Bissky Dziadyk",
                          given_family=[("Devin", "Bissky Dziadyk"), ("Devin Bissky", "Dziadyk")],
                          name_forms=["Bissky Dziadyk, Devin"])
        assert r.held and r.reason == "evidence disagrees"
        assert r.votes == {"Devin | Bissky Dziadyk": 3, "Devin Bissky | Dziadyk": 2}

    def test_a_clear_majority_wins(self):
        r = resolve_split("Inés Moreno De Barreda",
                          given_family=[("Inés", "Moreno de Barreda")] * 3 + [("Inés Moreno", "de Barreda")],
                          name_forms=["Moreno de Barreda, Ines"])
        assert (r.first, r.last, r.held) == ("Inés", "Moreno De Barreda", False)


class TestGeneratedForms:
    def test_generated_variants_alone_hold(self):
        r = resolve_split("Andrew Hughes Hallett", generated_forms=["Andrew Hallett", "A. Hallett"])
        assert r.held and r.reason == "only generated name variants"

    def test_generated_variants_add_to_real_evidence(self):
        r = resolve_split("Simon Donker van Heel", given_family=[("Simon", "Donker van Heel")],
                          generated_forms=["Donker van Heel, Simon"])
        assert (r.first, r.last, r.held) == ("Simon", "Donker van Heel", False)
        assert r.record_votes == {"Simon | Donker van Heel": 1}


class TestCandidates:
    def test_given_part_keeps_initials_and_nicknames(self):
        assert candidate_boundaries("Margaret G. Kallus".split()) == [2]
        assert candidate_boundaries("Yu Fai (Geoffrey) Kam".split()) == [3]

    def test_particles_stay_with_the_surname(self):
        assert candidate_boundaries("Juan Nicolas Herrera La Rotta".split()) == [1, 2, 3]
        assert candidate_boundaries("Mo Van de Sompel".split()) == [1]

    def test_a_suffix_is_never_the_whole_surname(self):
        assert candidate_boundaries("Edward S. Knotek II".split()) == [2]


class TestCollectors:
    def test_crossref_pairs_for_this_name_only(self):
        items = [{"author": [{"given": "Dario", "family": "Trujano-Ochoa"},
                             {"given": "Ana", "family": "Pérez"}]},
                 {"author": [{"family": "Consortium"}]}]
        assert given_family_from_crossref(items, "Dario Trujano Ochoa") == [("Dario", "Trujano-Ochoa")]

    def test_openalex_forms(self):
        author = {"display_name": "Dario Trujano-Ochoa",
                  "display_name_alternatives": ["Trujano Ochoa, Dario", "Dario Trujano-Ochoa"]}
        assert name_forms_from_openalex(author) == ["Dario Trujano-Ochoa", "Trujano Ochoa, Dario"]
        assert split("Dario Trujano Ochoa", name_forms=name_forms_from_openalex(author)) == (
            "Dario", "Trujano Ochoa", False)

    def test_schema_org_person(self):
        html = ('<script type="application/ld+json">{"@context":"https://schema.org",'
                '"@type":"Person","givenName":"Anna","familyName":"Schulze Tilling"}</script>'
                '<title>Anna Schulze Tilling | Bonn</title>')
        assert given_family_from_html(html, "Anna Schulze Tilling") == [("Anna", "Schulze Tilling")]
        assert title_from_html(html) == "Anna Schulze Tilling | Bonn"
        micro = ('<span itemprop="givenName">Anna</span> '
                 '<span itemprop="familyName">Schulze Tilling</span>')
        assert given_family_from_html(micro, "Anna Schulze Tilling") == [("Anna", "Schulze Tilling")]

    def test_bibliography_forms_skip_tails_of_longer_surnames(self):
        text = "Trujano-Ochoa, D. (2026). Efectos de una reforma. With Ochoa, M."
        assert inverted_forms_in_text("Dario Trujano Ochoa", text) == ["Trujano-Ochoa, D. (2026"]

    def test_handles(self):
        assert handles_in_text("contact j.castrocienfuegos@qmul.ac.uk or x@y.org") == [
            "j.castrocienfuegos", "x"]


def test_saint_is_no_initial_and_starts_a_surname():
    assert candidate_boundaries("Travis St. Clair".split()) == [1]
    assert candidate_boundaries("Henry St. George Brooke".split()) == [1, 3]
    assert candidate_boundaries("Md. S. Islam".split()) == [2]


def test_capital_i_e_y_stays_an_initial():
    assert candidate_boundaries("Johnny Noe E Ravalo".split()) == [3]
    assert candidate_boundaries("Mary Ann E Smith".split()) == [3]
