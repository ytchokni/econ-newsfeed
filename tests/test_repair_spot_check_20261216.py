"""Decisions of scripts/repair_spot_check_20261216.py."""
import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
_spec = importlib.util.spec_from_file_location("repair_spot_check_20261216", _SCRIPTS / "repair_spot_check_20261216.py")
repair = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repair)


def _r(rid, first, last, tracked=False):
    return {"id": rid, "first_name": first, "last_name": last, "tracked": tracked, "hidden": False}


@pytest.mark.parametrize("a, b, drop, why", [
    (_r(22175, "Claudia Williamson", "Kramer", True), _r(33620, "Claudia C.", "Williamson"), 33620, "untracked"),
    (_r(108249, "C.", "Gibbs"), _r(80843, "Chris", "Gibbs"), 108249, "initials"),
    (_r(88525, "M", "Carrillo"), _r(210457, "Mario", "Carillo"), 88525, "initials"),
    (_r(160401, "C.", "Yalç¼¶n"), _r(123475, "Cihan", "Yalçın"), 160401, "initials"),
    (_r(1, "Teresa", "Hötten"), _r(2, "Teresa", "H&uuml;tten"), 2, "garbled"),
])
def test_drop_side_picks_the_less_specific_record(a, b, drop, why):
    chosen, reason = repair._drop_side(a, b)
    assert chosen["id"] == drop and why in reason


@pytest.mark.parametrize("a, b", [
    (_r(1, "Jane", "Doe", True), _r(2, "Jane", "Doe", True)),   # two tracked records
    (_r(1, "Mario", "Carillo"), _r(2, "Mario", "Carrillo")),     # neither less specific
])
def test_drop_side_leaves_unclear_pairs_for_review(a, b):
    assert repair._drop_side(a, b) is None


@pytest.mark.parametrize("drop, keep", [
    (_r(1, "Amy Finkelstein Liran", "Einav"), _r(2, "Amy", "Finkelstein", True)),
    (_r(1, "Amy", "Finkelstein Liran Einav"), _r(2, "Amy", "Finkelstein", True)),
    (_r(1, "Dimitris Papanikolaou Vasia", "Panousi"), _r(2, "Dimitris", "Papanikolaou", True)),
    (_r(1, "Michael Jeffrey Andrews Aaron K.", "Chatterji"), _r(2, "Michael J.", "Andrews", True)),
    (_r(1, "Ramón Adalid Y±diz", "Akkaya"), _r(2, "Ramón", "Adalid", True)),
    (_r(1, "Diego Kaenzig Adrien", "Bilal"), _r(2, "Diego Raoul", "Känzig", True)),
    (_r(1, "Davide Ticchi,rea", "Vindigni"), _r(2, "Davide", "Ticchi", True)),
    (_r(1, "Daron Acemoglu", "Restrepo"), _r(2, "Daron", "Acemoglu", True)),   # "Acemoglu and Restrepo"
    (_r(1, "Lars Peter Hansen", "Jensen"), _r(2, "Lars Peter", "Hansen", True)),  # Jensen is 1 edit from Hansen
    (_r(1, "Mario Carrillo", "Carillo"), _r(2, "Mario", "Carrillo", True)),
    (_r(1, "Arthur Guillouzouic", "Le Corff"), _r(2, "Arthur", "Guillouzouic", True)),
])
def test_records_that_hold_a_second_person_are_not_dropped(drop, keep):
    assert repair._names_another_person(drop, keep)


@pytest.mark.parametrize("drop, keep", [
    (_r(1, "Edward S. Knotek II", "Knotek"), _r(2, "Edward S.", "Knotek II", True)),
    (_r(1, "Santiago", "Caicedo Soler"), _r(2, "Santiago", "Caicedo", True)),
    (_r(1, "Heinemann", "Friedrich"), _r(2, "Friedrich", "Heinemann", True)),
    (_r(1, "R.", "Blundell et al."), _r(2, "Richard", "Blundell", True)),
    (_r(1, "F. D'Acunto", "Last_name"), _r(2, "Francesco", "D'Acunto", True)),
    (_r(1, "Дмитрий", "Кирпищиков"), _r(2, "Dmitry", "Kirpishchikov", True)),
    (_r(1, "Patricio", "Domínguez"), _r(2, "Patricio", "Dominguez Rivera", True)),
    (_r(1, "C.", "Gibbs"), _r(2, "Chris", "Gibbs")),
    (_r(33620, "Claudia C.", "Williamson"), _r(22175, "Claudia Williamson", "Kramer", True)),
    (_r(1, "Max Friedrich", "Steinhardt"), _r(2, "Max F.", "Steinhardt", True)),
    (_r(1, "Juliana Jaramillo", "Echeverri"), _r(2, "Juliana", "Jaramillo-Echeverri", True)),
    (_r(1, "Arzu Kibris", "Author"), _r(2, "Arzu", "Kibris", True)),
    (_r(1, "Ragnhild Schreiner", "Last_name_missing"), _r(2, "Ragnhild", "Schreiner", True)),
    (_r(1, "M. Lorusso", "M. Lorusso"), _r(2, "Marco", "Lorusso", True)),
    (_r(1, "Jose-Victor", "Ríos Rull"), _r(2, "Jose-Victor", "Rios-Rull", True)),
    (_r(1, "Gabriel Chodorow", "Reich"), _r(2, "Gabriel", "Chodorow-Reich", True)),
])
def test_twins_with_one_person_in_the_name_are_still_dropped(drop, keep):
    assert not repair._names_another_person(drop, keep)


@pytest.mark.parametrize("given, looks, sure", [
    ("Ks", True, True), ("D R", True, True), ("Ac", True, False), ("M", True, False),
    ("Ed", False, False), ("Michael", False, False), ("Nancy N.", False, False),
])
def test_stored_vancouver_initials(given, looks, sure):
    assert repair._stored_vancouver(given) == (looks, sure)


def test_media_items_never_applies_without_reviewed_event_ids(monkeypatch):
    rows = {"pages": [{"url_id": 1, "url": "u"}],
            "events": [{"id": 17814, "paper_id": 576075, "title": "Saab vänder sig till startups", "pages": 1}]}
    calls = iter([rows["pages"], rows["events"], [{"raw_html": "<h3>Publikationer</h3><h3>Media</h3>"
                                                   "<p>Saab vänder sig till startups</p>"}]])
    monkeypatch.setattr(repair, "fetch_all", lambda *a, **k: next(calls))
    writes = []
    monkeypatch.setattr(repair.rri, "_write", lambda label, fn: writes.append(label) or True)
    monkeypatch.setattr(repair.rri, "APPLY", True)
    monkeypatch.setattr(repair, "MEDIA_EVENT_IDS", set())
    result = repair.media_items()
    assert result["events"] == 1 and result["allowed"] == 0 and writes == []


def test_paper_author_twins_holds_two_people_and_fused_names(monkeypatch):
    people = {r["id"]: r for r in [
        _r(66327, "Anindya S", "Chakrabarti", True), _r(150614, "A.", "Chakraborti"),
        _r(1, "Amy", "Finkelstein", True), _r(2, "Amy", "Finkelstein Liran Einav"),
        _r(80843, "Chris", "Gibbs"), _r(108249, "C.", "Gibbs"),
        _r(3, "Daron", "Acemoglu", True), _r(4, "Daron Acemoglu", "Restrepo"),
    ]}
    monkeypatch.setattr(repair, "_researchers", lambda: people)
    monkeypatch.setattr(repair, "_papers_authors",
                        lambda: {380357: [66327, 150614], 513891: [1, 2], 7: [80843, 108249], 9: [3, 4]})
    writes = []
    monkeypatch.setattr(repair.rri, "_write", lambda label, fn: writes.append(label) or True)
    monkeypatch.setattr(repair.rri, "APPLY", True)
    result = repair.paper_author_twins()
    assert writes == ["paper 7: drop 108249"]
    assert result["rows"] == 1 and result["review_pairs"] == 3


@pytest.mark.parametrize("drop, keep", [
    (_r(1, "Michael", "Jansen"), _r(2, "Michael", "Hansen", True)),
    (_r(1, "Peter", "Petersen"), _r(2, "Peter", "Pedersen", True)),
    (_r(1, "Scott", "Gelbach"), _r(2, "Scott", "Gehlbach", True)),
    (_r(1, "A.", "Chakraborti"), _r(2, "Anindya S", "Chakrabarti", True)),
    (_r(1, "Lars Peter Hansen", "Jensen"), _r(2, "Lars Peter", "Hansen", True)),
    (_r(1, "Michael", "Jans\ufffdn"), _r(2, "Michael", "Hansen", True)),       # garbled, but not Hansen
    (_r(1, "Peter", "Pedersen Holm"), _r(2, "Peter", "Petersen Holm", True)),  # shared word, rest differs
    (_r(1, "Ana", "Garcia Lopez"), _r(2, "Ana", "Garcia Perez", True)),
    (_r(1, "Teresa", "H&uuml;tten"), _r(2, "Teresa", "Hötten", True)),          # ü is not ö
    (_r(1, "Fanny", "Landau"), _r(2, "Fanny", "Landaud", True)),                # a letter added
    (_r(1, "Peter C.B.", "Phillip"), _r(2, "Peter C. B.", "Phillips", True)),
])
def test_surnames_a_letter_apart_go_to_review(drop, keep):
    assert repair._surname_typo(drop, keep)


@pytest.mark.parametrize("drop, keep", [
    (_r(1, "Bent E.", "Sorensen"), _r(2, "Bent E.", "Sørensen", True)),
    (_r(1, "Ludger", "Wößmann"), _r(2, "Ludger", "Woessmann", True)),
    (_r(1, "P.", "Orlowski"), _r(2, "Piotr", "Orłowski", True)),
    (_r(1, "Veli", "Yılancı"), _r(2, "Veli", "Yilanci", True)),
    (_r(1, "C.", "Yalç¼¶n"), _r(2, "Cihan", "Yalçın", True)),            # garbled
    (_r(1, "Teresa", "H&uuml;tten"), _r(2, "Teresa", "Hütten", True)),          # entity for the same letter
    (_r(1, "Santiago", "Caicedo Soler"), _r(2, "Santiago", "Caicedo", True)),
    (_r(1, "Gauriot", "Romain"), _r(2, "Romain", "Gauriot", True)),       # swapped
    (_r(1, "F. D'Acunto", "Last_name"), _r(2, "Francesco", "D'Acunto", True)),
    (_r(1, "Евгения", "Шенкман"), _r(2, "Evgeniya", "Shenkman", True)),
    (_r(1, "Juliana Jaramillo", "Echeverri"), _r(2, "Juliana", "Jaramillo-Echeverri", True)),
    (_r(1, "Hansen", "Lars Peter"), _r(2, "Lars Peter", "Hansen", True)),       # true swap
    (_r(1, "Ana", "Garcia"), _r(2, "Ana", "Garcia-Lopez", True)),
    (_r(1, "O.", "Gür tler"), _r(2, "Oliver", "Gürtler", True)),
    (_r(1, "Caterina", "Sotovieira"), _r(2, "Caterina", "Soto Vieira", True)),
    (_r(1, "Ana", "Rodriguez Garcia"), _r(2, "Ana", "Garcia", True)),
    (_r(1, "Michael", "Jans\ufffdn"), _r(2, "Michael", "Jansen", True)),       # garbled form of the same name
    (_r(33620, "Claudia C.", "Williamson"), _r(22175, "Claudia Williamson", "Kramer", True)),
])
def test_spelling_variants_are_not_surname_typos(drop, keep):
    assert not repair._surname_typo(drop, keep)


def test_reported_carrillo_pair_is_still_repaired(monkeypatch):
    people = {r["id"]: r for r in [_r(88525, "M", "Carrillo"), _r(210457, "Mario", "Carillo"),
                                   _r(5, "Scott", "Gelbach"), _r(6, "Scott", "Gehlbach", True)]}
    monkeypatch.setattr(repair, "_researchers", lambda: people)
    monkeypatch.setattr(repair, "_papers_authors", lambda: {560168: [88525, 210457], 406091: [5, 6]})
    writes = []
    monkeypatch.setattr(repair.rri, "_write", lambda label, fn: writes.append(label) or True)
    monkeypatch.setattr(repair.rri, "APPLY", True)
    result = repair.paper_author_twins()
    assert writes == ["paper 560168: drop 88525"] and result["review_pairs"] == 1
