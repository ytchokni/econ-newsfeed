"""Re-verification of pre-#244 OpenAlex identifiers (issue #266)."""
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from backend.enrichment import identifier_verification as iv
from backend.enrichment.identifier_verification import Verdict, classify


def work(wid, title, authors, doi=None, type_="article", abstract=None):
    return {
        "id": f"https://openalex.org/{wid}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "title": title,
        "type": type_,
        "authorships": [{"author": {"display_name": a, "id": f"https://openalex.org/A{i}"}}
                        for i, a in enumerate(authors)],
        "abstract_inverted_index": ({w: [i] for i, w in enumerate(abstract.split())} if abstract else None),
        "publication_year": 2017,
    }


ALTRUISM_WORK = work("W1547689330", "Altruism in Networks",
                     ["Renaud Bourlès", "Yann Bramoullé", "Eduardo Perez-Richet"], doi="10.3982/ecta13533")
ALTRUISM_AUTHORS = [{"first_name": "Renaud", "last_name": "Bourlès"},
                    {"first_name": "Eduardo", "last_name": "Perez-Richet"}]
PHACK_WORK = work("W3025280704", "A Proposed Specification Check for p-Hacking",
                  ["Abel Brodeur", "Scott Cook", "Anthony Heyes"], doi="10.1257/pandp.20201078")


class TestClassify:
    def test_135479_jeea_paper_with_econometrica_id_is_cleared(self):
        """135479 carries 406249's Econometrica DOI; same authors, so only the
        exact title match to another paper is clear evidence."""
        paper = {"id": 135479, "title": "Altruism and Risk Sharing in Networks"}
        verdict = classify(paper, ALTRUISM_WORK, ALTRUISM_AUTHORS, title_owner_id=406249)
        assert verdict == Verdict("cleared", "belongs_to_other_paper", 406249, False)

    def test_406249_owner_is_verified(self):
        paper = {"id": 406249, "title": "Altruism in Networks"}
        assert classify(paper, ALTRUISM_WORK, ALTRUISM_AUTHORS, 406249).verdict == "verified"

    def test_56037_carries_56036_pandp_doi(self):
        paper = {"id": 56037, "title": "Econometrics as evidence? Examining the 'causal' connections "
                                       "between financial speculation and commodities prices"}
        authors = [{"first_name": "Robert", "last_name": "Ackrill"}]
        verdict = classify(paper, PHACK_WORK, authors, title_owner_id=56036)
        assert (verdict.verdict, verdict.matched_paper_id) == ("cleared", 56036)

    def test_no_author_overlap_clears_even_without_owner(self):
        paper = {"id": 1, "title": "Econometrics as evidence?"}
        verdict = classify(paper, PHACK_WORK, [{"first_name": "Robert", "last_name": "Ackrill"}])
        assert verdict.verdict == "cleared" and verdict.reason == "no_author_overlap"

    def test_87182_chapter_with_whole_book_doi(self):
        book = work("W2153688434", "Energy Technology and Valuation Issues", ["Andre Dorsman"],
                    doi="10.1007/978-3-319-13746-9", type_="book")
        paper = {"id": 87182, "title": "The impact of environmental strengths and concerns on the "
                                       "accounting performance of firms in the energy sector"}
        verdict = classify(paper, book, [{"first_name": "Andre", "last_name": "Dorsman"}])
        assert verdict.reason == "book_mismatch" and verdict.verdict == "cleared"

    def test_book_without_authors_and_variant_title_is_review(self):
        # Without listed authors an author's own book cannot be told from someone else's.
        book = work("W2245975867", "War, Peace, and Prosperity in the Name of God: The Ottoman Role "
                    "in Europe's Socioeconomic Evolution", [], doi="10.7208/chicago/9780226232287.001.0001",
                    type_="book")
        paper = {"id": 2880, "title": "War, Peace and Prosperity in the Name of God"}
        verdict = classify(paper, book, [{"first_name": "Murat", "last_name": "Iyigun"}])
        assert verdict.verdict == "review" and verdict.reason == "book_has_no_authors"

    def test_book_without_authors_and_unrelated_title_is_cleared(self):
        book = work("W2153688434", "Energy Technology and Valuation Issues", [], type_="book")
        paper = {"id": 87182, "title": "The impact of environmental strengths and concerns on the "
                                       "accounting performance of firms in the energy sector"}
        verdict = classify(paper, book, [{"first_name": "Andre", "last_name": "Dorsman"}])
        assert verdict.verdict == "cleared" and verdict.reason == "book_mismatch"

    def test_working_paper_title_with_shared_authors_goes_to_review(self):
        """OpenAlex often keeps the working-paper title: never clear on title alone."""
        wp = work("W1", "Altruism, Insurance and Networks", ["Renaud Bourlès", "Yann Bramoullé"])
        paper = {"id": 2, "title": "Altruism and Risk Sharing in Networks"}
        assert classify(paper, wp, ALTRUISM_AUTHORS) == Verdict("review", "title_differs")

    def test_same_title_without_author_overlap_is_review_not_clear(self):
        namesake = work("W2", "Altruism in Networks", ["Wei Zhang"])
        paper = {"id": 3, "title": "Altruism in Networks"}
        assert classify(paper, namesake, ALTRUISM_AUTHORS).reason == "title_match_no_author_overlap"

    def test_typo_of_owner_title_is_review(self):
        """40670 "...aversioin..." vs 387697: a duplicate, not a wrong identifier."""
        w = work("W3", "Stated and revealed inequality aversion in three subject pools", ["Simon Gächter"])
        paper = {"id": 40670, "title": "Stated and revealed inequality aversioin three subject pools"}
        verdict = classify(paper, w, [{"first_name": "Simon", "last_name": "Gächter"}], title_owner_id=387697)
        assert verdict.reason == "near_duplicate_of_other_paper"

    def test_missing_work_and_missing_authors_are_review(self):
        paper = {"id": 4, "title": "Some paper"}
        assert classify(paper, None, ALTRUISM_AUTHORS).reason == "work_not_found"
        assert classify(paper, PHACK_WORK, []).reason == "paper_has_no_authors"
        assert classify(paper, work("W5", "Other", []), ALTRUISM_AUTHORS).reason == "work_has_no_authors"

    def test_accent_and_initial_surname_overlap(self):
        """Bramoulle without the accent still overlaps; given-name mismatch keeps a title match verified."""
        w = work("W6", "Altruism in Networks", ["Y. Bramoulle"])
        paper = {"id": 5, "title": "Altruism in Networks"}
        authors = [{"first_name": "Yann", "last_name": "Bramoullé"}]
        assert classify(paper, w, authors).verdict == "verified"

    def test_abstract_copied_from_work_is_cleared_with_it(self):
        w = work("W7", "Unrelated Title", ["Wei Zhang"], abstract="We study networks")
        paper = {"id": 6, "title": "Altruism", "abstract": "We study  networks"}
        assert classify(paper, w, ALTRUISM_AUTHORS).clear_abstract is True
        paper["abstract"] = "Our own abstract"
        assert classify(paper, w, ALTRUISM_AUTHORS).clear_abstract is False


class TestReviewFixes:
    def test_own_book_with_subtitle_is_review(self):
        book = work("W8", "Capital in the Twenty-First Century: An Analysis", ["Thomas Piketty"], type_="book")
        paper = {"id": 10, "title": "Capital in the Twenty-First Century"}
        assert classify(paper, book, [{"first_name": "Thomas", "last_name": "Piketty"}]).reason == "book_title_variant"

    def test_own_book_with_comma_or_one_word_changed_is_review(self):
        # 2880 and 70666 were cleared in the first prod batch although each is the author's own book.
        iyigun = work("W2245975867", "War, Peace, and Prosperity in the Name of God: The Ottoman Role "
                      "in Europe's Socioeconomic Evolution", ["Murat F. Iyigun"], type_="book")
        paper = {"id": 2880, "title": "War, Peace and Prosperity in the Name of God"}
        assert classify(paper, iyigun, [{"first_name": "Murat", "last_name": "Iyigun"}]).reason == "book_title_variant"
        rubin = work("W3198910013", "Data Science for Public Policy",
                     ["Jeffrey C. Chen", "Edward A. Rubin", "Gary J. Cornwall"], type_="book")
        paper = {"id": 70666, "title": "Data Science and Public Policy"}
        assert classify(paper, rubin, [{"first_name": "Edward", "last_name": "Rubin"}]).reason == "book_title_variant"

    def test_chapter_in_authors_edited_book_is_still_cleared(self):
        book = work("W4206256428", "The Wealth and Poverty of African States: Economic Growth, Living "
                    "Standards and Taxation since the Late Nineteenth Century", ["Morten Jerven"], type_="book")
        paper = {"id": 65567, "title": "State Capacity across the Twentieth Century: Evidence from Taxation"}
        assert classify(paper, book, [{"first_name": "Morten", "last_name": "Jerven"}]).reason == "book_mismatch"

    @pytest.mark.parametrize("ours, theirs", [
        ("The Political Economy of Trade", "The Political Economy of Aid"),
        ("Microeconomic Theory", "Macroeconomic Theory"),
        ("Urban Economics", "Rural Economics"),
        ("Health and Development", "Wealth and Development"),
    ])
    def test_book_one_content_word_apart_stays_cleared(self, ours, theirs):
        book = work("W10", theirs, ["Jane Doe"], type_="book")
        verdict = classify({"id": 10, "title": ours}, book, [{"first_name": "Jane", "last_name": "Doe"}])
        assert verdict.verdict == "cleared" and verdict.reason == "book_mismatch"

    @pytest.mark.parametrize("ours, theirs", [
        ("Rules of the Game", "Rule of the Game"),
        ("Financial Crisis in Europe", "Financial Crises in Europe"),
        ("Labor Markets & Institutions", "Labour Markets and Institutions"),
    ])
    def test_book_inflection_or_spelling_variant_is_review(self, ours, theirs):
        book = work("W11", theirs, ["Jane Doe"], type_="book")
        verdict = classify({"id": 11, "title": ours}, book, [{"first_name": "Jane", "last_name": "Doe"}])
        assert verdict.reason == "book_title_variant"

    def test_edited_volume_is_review(self):
        book = work("W9", "NBER Macroeconomics Annual, Volume 35", ["Martin Eichenbaum"], type_="edited-book")
        paper = {"id": 11, "title": "NBER Macroeconomics Annual 2020"}
        authors = [{"first_name": "Martin", "last_name": "Eichenbaum"}]
        assert classify(paper, book, authors).verdict == "review"

    def test_umlaut_transliteration_overlaps(self):
        w = work("W10", "Published Title", ["Hans Müller"])
        paper = {"id": 12, "title": "Working Paper Title"}
        assert classify(paper, w, [{"first_name": "Hans", "last_name": "Mueller"}]).reason == "title_differs"

    def test_romanisation_variant_is_review(self):
        w = work("W11", "Published Title", ["Wei Zhou"])
        paper = {"id": 13, "title": "Working Paper Title"}
        assert classify(paper, w, [{"first_name": "Wei", "last_name": "Chou"}]).reason == "possible_name_variant"


def _book(title, authors, wid="W20"):
    return work(wid, title, authors, type_="book")


class TestTitleVariants:
    """Spelling variants and typos of the same work go to review (false clears
    found by hand in production batches 1 and 2); content swaps stay cleared."""

    FAGUET = [{"first_name": "Jean-Paul", "last_name": "Faguet"}]
    DOE = [{"first_name": "Jane", "last_name": "Doe"}]

    def test_127606_ized_ised_is_review(self):
        book = _book("Decentralised Governance: Crafting Effective Democracies Around the World",
                     ["Jean-Paul Faguet", "Pal, Sarmistha"], "W4220701339")
        paper = {"id": 127606, "title": "Decentralized Governance: Crafting Effective Democracies Around the World"}
        assert classify(paper, book, self.FAGUET).reason == "book_title_variant"

    @pytest.mark.parametrize("ours, theirs", [
        ("Decentralized Governance", "Decentralised Governance"),
        ("The Organization of Industry", "The Organisation of Industry"),
        ("Analyzing Inequality", "Analysing Inequality"),
        ("Behavior and Institutions", "Behaviour and Institutions"),
        ("Modeling Growth", "Modelling Growth"),
        ("Labor Market Policy", "Labour Markets Policy"),  # two changes in one title
        ("Globalization and Labor Markets", "Globalisation and Labour Market"),
        ("Labor Markets and Policies in Europe", "Labour Market and Policy in Europe"),
        ("Labor Markets", "Labour Market"),
    ])
    def test_spelling_and_inflection_variants_are_review(self, ours, theirs):
        verdict = classify({"id": 20, "title": ours}, _book(theirs, ["Jane Doe"]), self.DOE)
        assert verdict == Verdict("review", "book_title_variant")

    @pytest.mark.parametrize("ours, theirs", [
        ("The Political Economy of Trade", "The Political Economy of Aid"),
        ("Microeconomic Theory", "Macroeconomic Theory"),
        ("Urban Economics", "Rural Economics"),
        ("Health and Development", "Wealth and Development"),
        ("The Economics of Education", "The Economics of Migration"),
        ("Growth in Europe", "Growth in Africa"),
        ("Development Economics", "Environmental Economics"),
        # One spelling change does not let a content swap through.
        ("Labor Markets in Europe", "Labour Markets in Africa"),
        ("Organization of Health Care", "Organisation of Wealth Care"),
        # Three inflections are too many.
        ("Markets, Policies and Institutions in Europe", "Market, Policy and Institution in Europe"),
        # Every content word inflected.
        ("Market Rules", "Markets Rule"),
    ])
    def test_content_swaps_stay_cleared(self, ours, theirs):
        verdict = classify({"id": 21, "title": ours}, _book(theirs, ["Jane Doe"]), self.DOE)
        assert verdict == Verdict("cleared", "book_mismatch")

    def test_375810_split_word_is_review(self):
        book = _book("Patente und Innovationen in der Industrialisierung: Wie Institutionen den technologischen "
                     "Wandel in den deutschen Staaten beeinflussten", ["Alexander Donges", "Felix Selgert"],
                     "W4390149149")
        paper = {"id": 375810, "title": "Patente und Innovationen in der Industrialisierun g"}
        authors = [{"first_name": "Felix", "last_name": "Selgert"}]
        assert classify(paper, book, authors).reason == "book_title_variant"
        # A split that leaves different letters is not the same word.
        paper = {"id": 375810, "title": "Patente und Innovationen in der Industrialisierun gen"}
        assert classify(paper, book, authors).reason == "book_mismatch"

    def test_381749_garbled_accent_is_review(self):
        book = _book("Filière forêt-bois et atténuation du changement climatique",
                     ["Alice Roux", "Antoine Colin", "Jean‐François Dhôte", "Bertrand Schmitt"], "W3038306972")
        paper = {"id": 381749, "title": "Filière forât-bois et atténuation du changement climatique : entre "
                                         "séquestration du carbone en forât et développement de la bioéconomie."}
        authors = [{"first_name": "Bertrand", "last_name": "Schmitt"}]
        assert classify(paper, book, authors).reason == "book_title_variant"
        # A plain-letter swap in the same place is a different word.
        paper = {"id": 381749, "title": "Filière forat-bois et atténuation du changement climatique"}
        book = _book("Filière foret-bois et atténuation du changement climatique", ["Bertrand Schmitt"])
        assert classify(paper, book, authors).reason == "book_mismatch"

    @pytest.mark.parametrize("ours, theirs", [
        # Short words one letter apart are different words (review of #310).
        ("Trade Shocks", "Track Shocks"),
        ("Price Dispersion", "Pride Dispersion"),
        ("Risk Sharing", "Rise Sharing"),
        ("Trade Policy", "Trade Politics"),
        ("Firm Exit and Risk", "Fire Exit and Rise"),
        ("Content Analysis", "Context Analysis"),
    ])
    def test_short_word_typos_are_not_variants(self, ours, theirs):
        assert not iv._title_variant(ours, theirs)
        verdict = classify({"id": 22, "title": ours}, _book(theirs, ["Jane Doe"]), self.DOE)
        assert verdict == Verdict("cleared", "book_mismatch")
        verdict = classify({"id": 22, "title": ours}, work("W23", theirs, ["Wei Zhang"]), self.DOE)
        assert verdict == Verdict("cleared", "no_author_overlap")

    @pytest.mark.parametrize("x, y, expected", [
        ("development", "developmen", True),   # typo: one letter dropped, long word
        ("crisis", "crises", True),
        ("analysis", "analyses", True),
        ("markets", "market", True),          # inflection
        ("policies", "policy", True),
        ("labour", "labor", True),             # spelling
        ("health", "wealth", False),           # one letter swapped: real words
        ("content", "context", False),
        ("microeconomic", "macroeconomic", False),
        ("margin", "marginal", False),         # not an inflection
        ("person", "personal", False),
        ("nation", "national", False),
        ("trade", "track", False),
        ("policy", "politics", False),
    ])
    def test_word_variant(self, x, y, expected):
        assert iv._word_variant(x, y) is expected

    def test_garbled_variant_needs_non_ascii_on_both_sides(self):
        assert iv._garbled_variant("forât", "forêt")
        assert not iv._garbled_variant("forat", "foret")
        assert not iv._garbled_variant("micro", "macro")
        assert not iv._garbled_variant("forât", "forat")  # accent only: equal after folding instead
        assert iv._word_variant("forât", "forat")

    def test_369281_function_word_and_dash_subtitle_on_authorless_book_is_review(self):
        book = _book("Contribution of the livestock sector to food security and sustainable agrifood systems", [],
                     "W7213974824")
        paper = {"id": 369281, "title": "Contribution of the livestock sector to food security and to sustainable "
                                        "agrifood systems – benefits, constraints, synergies and trade-offs"}
        authors = [{"first_name": "Jane", "last_name": "Doe"}]
        assert classify(paper, book, authors).reason == "book_has_no_authors"
        paper = {"id": 369281, "title": "Contribution of the fisheries sector to food security and to sustainable "
                                        "agrifood systems – benefits"}
        assert classify(paper, book, authors).reason == "book_mismatch"

    def test_235314_one_word_main_title_of_own_book_is_review(self):
        book = _book("Economy: Critical Essays in Human Geography", ["Ron A. Boschma", "Koen Frenken"], "W609008563")
        paper = {"id": 235314, "title": "Economy"}
        assert classify(paper, book, [{"first_name": "Koen", "last_name": "Frenken"}]).reason == "book_title_variant"

    def test_one_word_title_without_shared_author_or_equal_main_title_stays_cleared(self):
        book = _book("Economy: Critical Essays in Human Geography", [], "W609008563")
        paper = {"id": 235314, "title": "Economy"}
        assert classify(paper, book, [{"first_name": "Koen", "last_name": "Frenken"}]).reason == "book_mismatch"
        book = _book("Economics: Critical Essays in Human Geography", ["Koen Frenken"])
        assert classify(paper, book, [{"first_name": "Koen", "last_name": "Frenken"}]).reason == "book_mismatch"
        # 62435: a textbook named like the paper but by other authors.
        book = _book("Game Theory: An Introduction with Step-by-Step Examples",
                     ["Ana Espínola‐Arredondo", "Félix Muñoz-García"], "W4389370893")
        verdict = classify({"id": 62435, "title": "Game Theory"}, book, self.DOE)
        assert verdict == Verdict("cleared", "book_mismatch")

    @pytest.mark.parametrize("pid, ours, theirs", [
        # Chapters in unrelated or edited volumes from batches 1 and 2 stay cleared.
        (201284, "Detecting Money Laundering in the Real Estate Sector",
         "Money Laundering in the Real Estate Sector: Suspicious Properties"),
        (189795, "High-Skilled Immigration, STEM Employment, and Non-Routine-Biased Technical Change",
         "High-Skilled Migration to the United States and Its Economic Consequences"),
        (219127, "Maternal employment, fathers' childcare time and children's wellbeing",
         "Mothers in the Labor Market"),
        (181004, "Toward Inclusive Territories Through Entrepreneurial Dynamics, volume 1",
         "Inclusive Territories 1: Role of Enterprises and Organizations"),
        (88003, "Determinants and Consequences of International Migration",
         "New Frontiers in Interregional Migration Research"),
    ])
    def test_chapters_in_edited_volumes_stay_cleared(self, pid, ours, theirs):
        verdict = classify({"id": pid, "title": ours}, _book(theirs, ["Jane Doe"]), self.DOE)
        assert verdict == Verdict("cleared", "book_mismatch")

    def test_356209_typo_with_corporate_author_is_review(self):
        report = work("W7160105849", "Global Value Chains and Inclusive Developmen: Asian Development Policy "
                      "Report 2026", ["Asian Development Bank"], type_="report")
        paper = {"id": 356209, "title": "Global Value Chains and Inclusive Development: Asian Development "
                                        "Policy Report 2026"}
        verdict = classify(paper, report, [{"first_name": "Jane", "last_name": "Doe"}])
        assert verdict == Verdict("review", "title_variant_no_author_overlap")

    @pytest.mark.parametrize("pid, ours, theirs, type_", [
        # Datasets, RSS discussion pieces, JEL book reviews and other works keep their clears.
        (190553, "Population diversity and economic growth: A meta-regression analysis",
         "Replication Data for: Population Diversity and Economic Growth: A Meta-Regression Analysis", "dataset"),
        (162597, "A discussion on: Sparse graphs using exchangeable random measures by F. Caron and E.B. Fox",
         "Sparse Graphs Using Exchangeable Random Measures", "article"),
        (184079, 'Review of "Europe Isn\'t Working" (L. Elliott and D. Atkinson)', "Book Reviews", "article"),
        (209071, "Financial Development and Economic Growth: A Meta-Analysis",
         "The effect of financial development on economic growth: a meta-analysis", "article"),
        (195298, "Winter is coming? Zombie firms and ownership type in Canada", "Zombie firms in Canada", "article"),
        (60369, "Editorial", "Editorial: Inequality and the future of capitalism", "article"),
        (60369, "Editorial", "Editorial: Inequality and the future of capitalism", "dissertation"),
        (1, "Growth in Europe", "Growth in Africa", "article"),
    ])
    def test_no_author_overlap_clears_that_were_right_stay_cleared(self, pid, ours, theirs, type_):
        w = work("W21", theirs, ["Wei Zhang"], type_=type_)
        verdict = classify({"id": pid, "title": ours}, w, [{"first_name": "Jane", "last_name": "Doe"}])
        assert verdict == Verdict("cleared", "no_author_overlap")

    @pytest.mark.parametrize("ours, theirs, type_", [
        # Generic thesis titles by someone else are other works, typo-level match or not.
        ("Essays in Labor Economics", "Essays on Labor Economics", "dissertation"),
        ("Three Essays in Development Economics", "Three Essays on Development Economics", "dissertation"),
        ("Essays in Labor Economics", "Essays in Labor Economics: Evidence from Brazil", "dissertation"),
        ("Three Essays in Development Economics", "Three Essays in Development Economic", "article"),
        # Thesis-like titles with specific topics too (second review of #310).
        ("Essays on Firm Dynamics", "Essays in Firm Dynamics", "dissertation"),
        ("Essays on Education and Inequality", "Essays in Education and Inequality", "dissertation"),
        ("Three Essays on Household Behavior", "Three Essays in Household Behaviour", "dissertation"),
        ("Essays on Firm Dynamics", "Essays on Firm Dynamics: Evidence from Chile", "dissertation"),
        ("Essays on Firm Dynamics", "Essays in Firm Dynamics", "article"),
    ])
    def test_generic_thesis_titles_without_shared_author_stay_cleared(self, ours, theirs, type_):
        w = work("W24", theirs, ["Wei Zhang"], type_=type_)
        verdict = classify({"id": 23, "title": ours}, w, [{"first_name": "Jane", "last_name": "Doe"}])
        assert verdict == Verdict("cleared", "no_author_overlap")

    def test_369052_dissertation_main_title_is_review(self):
        thesis = work("W7215050037", "AI at work: how AI reshapes work and workers’ labour market outcomes",
                      ["Pelin Özgül"], type_="dissertation")
        paper = {"id": 369052, "title": "AI at work"}
        authors = [{"first_name": "Jane", "last_name": "Doe"}]
        assert classify(paper, thesis, authors) == Verdict("review", "dissertation_title_no_author_overlap")
        # Only for theses: an article by others with that main title is another work.
        article = work("W22", "AI at work: how AI reshapes work and workers’ labour market outcomes",
                       ["Pelin Özgül"])
        assert classify(paper, article, authors) == Verdict("cleared", "no_author_overlap")
        # And only for the thesis's own main title.
        assert classify({"id": 369052, "title": "AI at home"}, thesis, authors).verdict == "cleared"


class TestFetchWorks:
    def test_batches_filter_and_falls_back_to_singleton(self):
        ids = [f"W{i}" for i in range(60)]
        first = MagicMock(status_code=200)
        first.json.return_value = {"results": [work(f"W{i}", f"T{i}", ["A B"]) for i in range(49)]}
        second = MagicMock(status_code=200)
        second.json.return_value = {"results": [work(f"W{i}", f"T{i}", ["A B"]) for i in range(50, 60)]}
        missing = MagicMock(status_code=404)
        session = MagicMock()
        session.get.return_value = missing
        with patch.object(iv.openalex, "_get_session", return_value=session), \
             patch.object(iv.openalex, "_get_with_retry", side_effect=[first, second]) as get, \
             patch.object(iv.time, "sleep"):
            cache = {}
            works = iv.fetch_works(ids, cache)
        assert get.call_count == 2
        assert get.call_args_list[0].args[2]["filter"].count("|") == 49
        assert works["W49"] is None  # merged/deleted: singleton said 404
        assert works["W0"]["title"] == "T0"
        # A cached rerun spends nothing.
        with patch.object(iv.openalex, "_get_with_retry") as get_again:
            assert iv.fetch_works(ids, cache) == works
        get_again.assert_not_called()

    def test_budget_exhaustion_propagates(self):
        with patch.object(iv.openalex, "_get_session"), \
             patch.object(iv.openalex, "_get_with_retry", side_effect=iv.openalex._BudgetExhausted):
            with pytest.raises(iv.BudgetExhausted):
                iv.fetch_works(["W1"], {})

    def test_transient_singleton_error_is_not_cached(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"results": []}
        session = MagicMock()
        session.get.side_effect = iv.requests.ConnectionError("boom")
        with patch.object(iv.openalex, "_get_session", return_value=session), \
             patch.object(iv.openalex, "_get_with_retry", return_value=resp), \
             patch.object(iv.time, "sleep"):
            cache = {}
            assert iv.fetch_works(["W1"], cache) == {}
        assert cache == {}


class TestApplyVerdict:
    @pytest.fixture
    def cursor(self):
        with patch.object(iv, "get_connection") as get_conn:
            conn = MagicMock()
            conn.__enter__.return_value = conn
            get_conn.return_value = conn
            yield conn, conn.cursor.return_value

    PAPER = {"id": 56037, "openalex_id": "W3025280704", "doi": "10.1257/pandp.20201078", "title": "x"}

    def test_clear_removes_identifier_coauthors_topics_and_link_doi(self, cursor):
        conn, cur = cursor
        cur.fetchone.return_value = {"openalex_id": "W3025280704", "doi": "10.1257/pandp.20201078", "abstract": None}
        coauthors = [{"display_name": "Abel Brodeur", "openalex_author_id": "A1"}]
        topics = [{"openalex_topic_id": "T1", "topic_name": "p-hacking", "subfield_name": None,
                   "field_name": None, "domain_name": None, "score": Decimal("0.9")}]
        links = [{"id": 7, "doi": "10.1257/PANDP.20201078"}, {"id": 8, "doi": "10.1093/other"}]
        cur.fetchall.side_effect = [coauthors, topics, links]
        assert iv.apply_verdict(self.PAPER, PHACK_WORK, Verdict("cleared", "belongs_to_other_paper", 56036))
        sql = [c.args[0] for c in cur.execute.call_args_list]
        update = next(c for c in cur.execute.call_args_list if c.args[0].lstrip().startswith("UPDATE papers"))
        assert "openalex_id = NULL" in update.args[0] and "enrichment_attempted_at = NULL" in update.args[0]
        assert update.args[1] == (True, False, 56037)
        assert any("DELETE FROM openalex_coauthors" in s for s in sql)
        assert any("DELETE FROM paper_topics" in s for s in sql)
        link_updates = [c.args[1] for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE paper_links")]
        assert link_updates == [(7,)]
        insert = next(c for c in cur.execute.call_args_list if "INSERT INTO openalex_identifier_checks" in c.args[0])
        assert insert.args[1][:5] == (56037, "W3025280704", "10.1257/pandp.20201078", "cleared", "belongs_to_other_paper")
        backup = json.loads(insert.args[1][-1])
        assert backup["doi"] == "10.1257/pandp.20201078" and backup["doi_cleared"] is True
        assert backup["coauthors"] == coauthors and backup["topics"][0]["score"] == "0.9"
        assert backup["links"] == [{"id": 7, "doi": "10.1257/PANDP.20201078"}]
        conn.commit.assert_called_once()

    def test_verified_only_records(self, cursor):
        conn, cur = cursor
        cur.fetchone.return_value = {"openalex_id": "W3025280704", "doi": "10.1257/pandp.20201078", "abstract": None}
        assert iv.apply_verdict(self.PAPER, PHACK_WORK, Verdict("verified", "title_and_author_match"))
        sql = [c.args[0] for c in cur.execute.call_args_list]
        assert not any(s.lstrip().startswith(("UPDATE", "DELETE")) for s in sql)
        assert any("INSERT INTO openalex_identifier_checks" in s for s in sql)

    def test_keeps_doi_that_is_not_the_works(self, cursor):
        _, cur = cursor
        cur.fetchone.return_value = {"openalex_id": "W3025280704", "doi": "10.9999/merged", "abstract": None}
        cur.fetchall.side_effect = [[], [], [{"id": 5, "doi": "10.9999/merged"}]]
        paper = {**self.PAPER, "doi": "10.9999/merged"}
        iv.apply_verdict(paper, PHACK_WORK, Verdict("cleared", "no_author_overlap"))
        update = next(c for c in cur.execute.call_args_list if c.args[0].lstrip().startswith("UPDATE papers"))
        assert update.args[1][0] is False
        # The kept DOI's link is not nulled.
        assert not [c for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE paper_links")]

    def test_skips_when_identifier_changed_since_planning(self, cursor):
        conn, cur = cursor
        cur.fetchone.return_value = {"openalex_id": "W999", "doi": None, "abstract": None}
        assert iv.apply_verdict(self.PAPER, PHACK_WORK, Verdict("cleared", "no_author_overlap")) is False
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()


def test_plan_batch_uses_title_owner_lookup():
    papers = [{"id": 135479, "title": "Altruism and Risk Sharing in Networks", "openalex_id": "W1547689330",
               "doi": "10.3982/ecta13533"},
              {"id": 9, "title": "Pending", "openalex_id": "W404", "doi": None}]
    with patch.object(iv, "_authors_for", return_value={135479: ALTRUISM_AUTHORS}), \
         patch.object(iv, "find_papers_by_titles",
                      return_value={"Altruism in Networks": {"id": 406249, "title": "Altruism in Networks"}}):
        plan = iv.plan_batch(papers, {"W1547689330": ALTRUISM_WORK})
    assert [(p["id"], v.reason) for p, _, v in plan] == [(135479, "belongs_to_other_paper")]


class TestUndo:
    @pytest.fixture
    def cursor(self):
        with patch.object(iv, "get_connection") as get_conn:
            conn = MagicMock()
            conn.__enter__.return_value = conn
            get_conn.return_value = conn
            yield conn, conn.cursor.return_value

    BACKUP = json.dumps({
        "doi": "10.1007/978-3-319-13746-9", "abstract": "Old abstract", "enrichment_attempted_at": "2026-10-13 10:00:43",
        "coauthors": [{"display_name": "Andre Dorsman", "openalex_author_id": "A9"}],
        "topics": [{"openalex_topic_id": "T2", "topic_name": "Energy", "subfield_name": None, "field_name": None,
                    "domain_name": None, "score": "0.5"}],
        "links": [{"id": 70, "doi": "10.1007/978-3-319-13746-9"}],
    })

    def test_restores_87182_and_marks_check_undone(self, cursor):
        conn, cur = cursor
        cur.fetchone.side_effect = [{"backup": self.BACKUP}, {"openalex_id": None}]
        assert iv.undo_clear(87182, "W2153688434") == "restored"
        calls = cur.execute.call_args_list
        update = next(c for c in calls if c.args[0].lstrip().startswith("UPDATE papers"))
        assert update.args[1] == ("W2153688434", "10.1007/978-3-319-13746-9", "Old abstract",
                                  "2026-10-13 10:00:43", 87182)
        assert next(c for c in calls if c.args[0].startswith("UPDATE paper_links")).args[1] == \
            ("10.1007/978-3-319-13746-9", 70, 87182)
        check = next(c for c in calls if c.args[0].lstrip().startswith("UPDATE openalex_identifier_checks"))
        assert check.args[1] == ("undone", 87182, "W2153688434")
        assert cur.executemany.call_count == 2
        conn.commit.assert_called_once()

    def test_skips_re_enriched_paper(self, cursor):
        conn, cur = cursor
        cur.fetchone.side_effect = [{"backup": self.BACKUP}, {"openalex_id": "W_new"}]
        assert iv.undo_clear(87182, "W2153688434") == "re_enriched"
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()


class TestWorkCache:
    def test_compact_work_keeps_only_comparison_fields(self):
        w = iv.compact_work(work("W7", "Unrelated Title", ["Wei Zhang"], doi="10.1/x", type_="Book",
                                 abstract="We study networks"))
        assert w == {"id": "W7", "doi": "10.1/x", "title": "Unrelated Title", "type": "book",
                     "author_names": ["Wei Zhang"], "abstract_hash": iv.abstract_hash("we  study NETWORKS")}
        assert iv.compact_work(w) is w

    def test_persisted_works_are_reused(self):
        cached = {"W1": iv.compact_work(ALTRUISM_WORK), "W2": None}
        with patch.object(iv, "load_cached_works", return_value=cached) as load, \
             patch.object(iv.openalex, "_get_with_retry") as get:
            works = iv.fetch_works(["W1", "W2"], {}, persist=True)
        get.assert_not_called()
        load.assert_called_once()
        assert works == cached

    def test_fetched_chunk_is_stored_immediately(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"results": [work("W1", "T1", ["A B"])]}
        with patch.object(iv, "load_cached_works", return_value={}), \
             patch.object(iv, "store_cached_works") as store, \
             patch.object(iv.openalex, "_get_session"), \
             patch.object(iv.openalex, "_get_with_retry", return_value=resp), \
             patch.object(iv.time, "sleep"):
            iv.fetch_works(["W1"], {}, persist=True)
        assert store.call_args.args[0]["W1"]["title"] == "T1"


class TestReclassifyCleared:
    """--reclassify-cleared restores earlier clears today's rules send to review."""

    def test_restores_only_clears_now_sent_to_review(self, capsys, tmp_path):
        from scripts import reverify_openalex_ids as script

        papers = [
            {"id": 127606, "title": "Decentralized Governance: Crafting Effective Democracies Around the World",
             "doi": None, "openalex_id": "W4220701339", "abstract": None, "cleared_reason": "book_mismatch"},
            {"id": 87182, "title": "The impact of environmental strengths and concerns on the accounting "
                                   "performance of firms in the energy sector",
             "doi": None, "openalex_id": "W2153688434", "abstract": None, "cleared_reason": "book_mismatch"},
            {"id": 9, "title": "Not cached", "doi": None, "openalex_id": "W9", "abstract": None,
             "cleared_reason": "no_author_overlap"},
        ]
        works = {
            "W4220701339": iv.compact_work(_book(
                "Decentralised Governance: Crafting Effective Democracies Around the World",
                ["Jean-Paul Faguet"], "W4220701339")),
            "W2153688434": iv.compact_work(_book("Energy Technology and Valuation Issues", ["Andre Dorsman"],
                                                 "W2153688434")),
        }
        authors = {127606: [{"first_name": "Jean-Paul", "last_name": "Faguet"}],
                   87182: [{"first_name": "Andre", "last_name": "Dorsman"}]}
        args = MagicMock(apply=True, log=None)
        with patch.object(iv, "get_cleared_for_reclassification", return_value=papers), \
             patch.object(iv, "load_cached_works", return_value=works), \
             patch.object(iv, "_authors_for", side_effect=lambda ids: {i: authors.get(i, []) for i in ids}), \
             patch.object(iv, "_title_owners", return_value={}), \
             patch.object(iv, "undo_clear", return_value="restored") as undo, \
             patch.object(iv, "fetch_works") as fetch, \
             patch.object(script, "_reclassify_log_path", return_value=tmp_path / "reclassify.log"):
            script._reclassify_cleared(args)
        undo.assert_called_once_with(127606, "W4220701339", reason="book_title_variant (was book_mismatch)")
        logged = (tmp_path / "reclassify.log").read_text()
        assert "book_mismatch" in logged and "[127606]" in logged and "[restored]" in logged
        fetch.assert_not_called()
        out = capsys.readouterr().out
        assert "'still cleared': 1" in out and "'not in work cache (skipped)': 1" in out

    def test_log_defaults_to_backups_only_with_apply(self, tmp_path):
        from scripts import reverify_openalex_ids as script

        assert script._reclassify_log_path(MagicMock(apply=False, log=None)) is None
        assert script._reclassify_log_path(MagicMock(apply=False, log=str(tmp_path / "x.log"))) == tmp_path / "x.log"
        with patch.object(script.Path, "is_dir", return_value=True), patch.object(script.os, "access", return_value=True):
            path = script._reclassify_log_path(MagicMock(apply=True, log=None))
        assert str(path).startswith("/backups/reverify-reclassify-")

    def test_apply_refuses_without_a_writable_log_location(self):
        from scripts import reverify_openalex_ids as script

        with patch.object(script.Path, "is_dir", return_value=False), pytest.raises(SystemExit, match="--log"):
            script._reclassify_log_path(MagicMock(apply=True, log=None))
        with patch.object(script.Path, "is_dir", return_value=True), patch.object(script.os, "access", return_value=False), \
                pytest.raises(SystemExit):
            script._reclassify_log_path(MagicMock(apply=True, log=None))

    def test_undo_clear_records_the_new_reason(self):
        with patch.object(iv, "get_connection") as get_conn:
            conn = MagicMock()
            conn.__enter__.return_value = conn
            get_conn.return_value = conn
            cur = conn.cursor.return_value
            cur.fetchone.side_effect = [{"backup": json.dumps({"doi": None})}, {"openalex_id": None}]
            assert iv.undo_clear(1, "W1", reason="book_title_variant") == "restored"
        check = next(c for c in cur.execute.call_args_list
                     if c.args[0].lstrip().startswith("UPDATE openalex_identifier_checks"))
        assert check.args[1] == ("book_title_variant", 1, "W1")
