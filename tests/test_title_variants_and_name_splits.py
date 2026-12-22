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
    assert spelling_variant_title(a, b, {})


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
    assert not spelling_variant_title(a, b, {})


def test_spelling_variants_merge_only_with_the_same_authors():
    a = {"title": "Does Information about Legal Migratio Pathways Reduce Irregular Migration Aspirations?",
         "doi": None, "openalex_id": None}
    b = {"title": "Does Information about Legal Migration Pathways Reduce Irregular Migration Aspirations?",
         "doi": "10.2139/ssrn.5353691", "openalex_id": "W4412942091"}
    assert _compatible_identity({**a, "author_ids": [2, 136, 137]}, {**b, "author_ids": [2, 136, 137]}, {})
    assert not _compatible_identity({**a, "author_ids": [2, 136]}, {**b, "author_ids": [2, 137]}, {})


def test_one_full_name_split_in_two_places_is_one_author():
    # 140 "Mame Mor Anta" Syll and 6859 "Mame Mor" "Anta Syll" on paper 11418
    assert same_paper_author("Mame Mor Anta", "Syll", "Mame Mor", "Anta Syll")
    assert same_paper_author("Maliha", "Noshin Khan", "Maliha Noshin", "Khan")
    assert same_paper_author("Steven L.", "Fullerton", "Steven", "L. Fullerton")
    # Short names are left to the usual rules.
    assert not same_paper_author("Li", "Na", "Lin", "A")


@pytest.mark.parametrize("a, b", [
    ("Rural Counties and the Growth of Manufacturing Employment", "Rural Countries and the Growth of Manufacturing Employment"),
    ("Patent Leave and the Labor Supply of Young Mothers in Europe", "Parent Leave and the Labor Supply of Young Mothers in Europe"),
    ("Prices and Incentives in Research Tournaments for Innovation", "Prizes and Incentives in Research Tournaments for Innovation"),
    ("Lending Standards and the Business Cycle in Advanced Economies", "Landing Standards and the Business Cycle in Advanced Economies"),
])
def test_one_edit_between_two_real_words_is_not_a_typo(a, b):
    from backend.enrichment.paper_merge import spelling_variant_kind, title_vocabulary
    others = ["Counties", "Countries", "Patent", "Parent", "Prices", "Prizes", "Lending", "Landing"] * 3
    vocabulary = title_vocabulary(others)
    assert spelling_variant_kind(a, b, vocabulary) == "real_words"
    assert not spelling_variant_title(a, b, vocabulary)
    # Without a vocabulary the typo path is off altogether.
    assert not spelling_variant_title(a, b)


def test_a_rare_misspelling_is_still_a_typo():
    from backend.enrichment.paper_merge import title_vocabulary
    vocabulary = title_vocabulary(["Migration and Pathways"] * 5 + ["Legal Migratio Pathways"])
    assert spelling_variant_title(
        "Does Information about Legal Migratio Pathways Reduce Irregular Migration Aspirations?",
        "Does Information about Legal Migration Pathways Reduce Irregular Migration Aspirations?", vocabulary)


def test_merged_twins_keep_the_accented_spelling():
    import importlib.util
    from pathlib import Path
    from backend.database.identity import _norm_text
    spec = importlib.util.spec_from_file_location(
        "repair_spot_check_20261219",
        Path(__file__).resolve().parent.parent / "scripts" / "repair_spot_check_20261219.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._accents("Jose Luis Peydró") > mod._accents("Jose-Luis Peydro")
    assert mod._accents("Antonio Nicolò") > mod._accents("Antonio Nicolo'")
    assert mod._accents("Francesco D’Acunto") == mod._accents("Francesco D'Acunto")
    assert _norm_text("Antonio Nicolo'") == _norm_text("Antonio Nicolò")
    assert mod._accents("Małgorzata Walerych") == 1 and mod._accents("Sinem Hacıoğlu Hoke") == 2
    assert mod._accents("Rasmus Rold Sørensen") == 1 and mod._accents("Ruxandra Ciupagea Ștefănescu") == 2
    # Mojibake and other scripts are never taken as the better spelling.
    for garbled in ("Martina Janఋoková", "Fatih ౚetin", "Ramón Adalid YƱldƱz Akkaya", "Марина Завертяева"):
        assert mod._accents(garbled) == -1
    assert mod._accents("Gaston Garcıa Zavaleta") == -1 and mod._accents("Birol Kanık") == -1
    assert mod._accents("Sinem Hacıoğlu Hoke") == 2
    assert not mod._keeps_accents("Ayşe Hümeyra Bilge", "Ayşé Hûmeyra Bilge")
    assert mod._keeps_accents("Juan-Andrés Rodriguez", "Juan Andrés Rodríguez")


def test_accent_transfer_keeps_the_kept_records_split():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "repair_spot_check_20261219_t",
        Path(__file__).resolve().parent.parent / "scripts" / "repair_spot_check_20261219.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    t = mod._transfer_accents
    assert t(("Jose Maria", "Garcia Lopez"), "José María García López") == ("José María", "García López")
    assert t(("Jose-Luis", "Peydro"), "Jose Luis Peydró") == ("Jose-Luis", "Peydró")
    assert t(("Ozge", "Senay"), "Özge Şenay") == ("Özge", "Şenay")
    assert t(("C. Katharina", "Spiess"), "C. Katharina Spieß") == ("C. Katharina", "Spieß")
    assert t(("Malgorzata", "Walerych"), "Małgorzata Walerych") == ("Małgorzata", "Walerych")
    assert t(("Antonio", "Nicolo'"), "Antonio Nicolò") == ("Antonio", "Nicolò")
    assert t(("Alice", "Zoppe'"), "Alice Zoppé") == ("Alice", "Zoppé")
    assert t(("Derry", "O'Brien"), "Derry Ó'Brien") == ("Derry", "Ó'Brien")  # not word-final
    assert t(("MARIA", "LOPEZ"), "María López") == ("MARÍA", "LÓPEZ")
    assert t(("Anna", "Smith"), "Anna Smyth") is None


def _split_module(monkeypatch, people, papers, skip):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "repair_spot_check_20261219_skip",
        Path(__file__).resolve().parent.parent / "scripts" / "repair_spot_check_20261219.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    by_id = {p["id"]: dict(p, openalex_author_id=p.get("openalex_author_id"), hidden=False,
                           n_urls=p.get("n_urls", 0), n_pubs=p.get("n_pubs", 1)) for p in people}
    monkeypatch.setattr(mod, "fetch_all", lambda sql, params=None: [{"m": max(papers)}])
    monkeypatch.setattr(mod, "_authors_by_paper", lambda lo, hi: {
        pid: [dict(id=i, first_name=by_id[i]["first_name"], last_name=by_id[i]["last_name"], author_order=n)
              for n, i in enumerate(ids)] for pid, ids in papers.items() if lo <= pid <= hi})
    monkeypatch.setattr(mod, "_people", lambda ids: {i: by_id[i] for i in ids})
    reports = {}
    monkeypatch.setattr(mod, "_sample", lambda name, items, fmt: reports.__setitem__(name, list(items)))
    writes = []
    monkeypatch.setattr(mod.rri, "_write", lambda label, fn, record=True: writes.append(label) or True)
    mod.SKIP_RESEARCHERS.clear()
    mod.SKIP_RESEARCHERS.update(skip)
    return mod, reports, writes


def test_skip_researchers_leaves_the_whole_group_alone(monkeypatch):
    people = [{"id": 1, "first_name": "Mame Mor Anta", "last_name": "Syll", "n_urls": 1},
              {"id": 2, "first_name": "Mame Mor", "last_name": "Anta Syll"},
              {"id": 3, "first_name": "Mame", "last_name": "Mor Anta Syll"},
              {"id": 7, "first_name": "Maria Luisa", "last_name": "Lopez", "n_urls": 1},
              {"id": 8, "first_name": "Maria", "last_name": "Luisa Lopez"}]
    papers = {10: [1, 2], 11: [1, 3], 12: [7, 8]}
    mod, reports, writes = _split_module(monkeypatch, people, papers, {2})
    out = mod.split_name_twins()
    assert [g["ids"] for g in reports["split_name_twins_skipped"]] == [[1, 2, 3]]
    assert all(m["keep"] not in (1, 2, 3) and m["dup"] not in (1, 2, 3) for m in reports["split_name_twins"])
    assert not any(str(x) in w for w in writes for x in ("-> 1", "1/", "/2", "/3", "rename 1"))
    assert writes == ["merge 8 -> 7"] and out["skipped"] == 1


def test_skip_covers_the_accent_source(monkeypatch):
    people = [{"id": 41598, "first_name": "Leon Fernandez", "last_name": "Brennan", "n_urls": 1, "n_pubs": 3},
              {"id": 200740, "first_name": "Léon Fernández", "last_name": "Brennan"}]
    # The twins share a paper with the same letters split the same way, but
    # spelled differently: an accent split of first/last.
    people[1]["first_name"], people[1]["last_name"] = "Léon", "Fernández Brennan"
    papers = {190264: [41598, 200740]}
    mod, reports, writes = _split_module(monkeypatch, people, papers, {200740})
    mod.split_name_twins()
    assert writes == [] and reports["split_name_twins_accents"] == []
    mod, reports, writes = _split_module(monkeypatch, people, papers, set())
    mod.split_name_twins()
    assert writes == ["merge 200740 -> 41598", "rename 41598"]
