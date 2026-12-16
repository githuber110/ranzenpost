import pytest

from app import reportcrawl, reportexplore
from app.reportcrawl import menu_shape
from tests.test_diagnostics import SCHOOL_ONE_URL
from tests.test_report_exploration import assert_private, guessed_row, html_answer, json_answer, nav, structure

ROW = guessed_row("althaus-fm", "althaus-fm", "/iserv/althaus-fm/")
BASE = "/iserv/althaus-fm/forms"
CARD = """
<div class="card mb-3"><div class="card-header"><h3 class="card-title">Allergien Mia Musterkind</h3>%s</div>
<div class="card-body" data-deadline="2026-11-22" data-form="812"><p>Eltern von Klasse 7b. Bitte bis Sonntag, 22.11.26 ausfüllen.</p>
<a class="btn" href="/iserv/althaus-fm/forms/812/participate">Ausfüllen</a>
<a class="btn" href="/iserv/althaus-fm/forms/submissions?form=812">Meine Abgaben</a></div></div>
"""
LANDING = """
<html><head><title>Krankmeldung Juni</title><script src="/iserv/althaus-fm/static/js/forms.js"></script></head><body>
<nav><div class="card"><a href="/iserv/mail">Mail</a></div></nav>
<a href="/iserv/althaus-fm/forms/submissions">Meine Abgaben</a><a href="/iserv/althaus-fm/forms/request">Meine Anträge</a>
<a href="/iserv/althaus-fm/forms/submissions/55">Letzte Abgabe</a>
<a href="/iserv/althaus-fm/forms/55">Abgabe</a>
<a href="/iserv/althaus-fm/forms/3f1c9a52-7d1e-4a77-9b9b-0a1b2c3d4e5f">Abgabe</a>
<a href="/iserv/althaus-fm/forms/a1b2c3d4e5">Abgabe</a>
<a href="/iserv/althaus-fm/forms/export">Export</a><a href="/iserv/althaus-fm/forms/new">Neu</a>
<a href="/iserv/althaus-fm/forms/klassenfahrt">Klassenfahrt</a><a href="/iserv/althaus-fm/forms/anlegen">Anlegen</a>
<button>Krankmeldung Juni</button><form id="form-812" method="post" action="/iserv/althaus-fm/forms/812">
<label for="f812">April's Krankmeldung Juni</label><input id="f812" name="answer_812" value="krank">
<select name="klasse"><option value="krank, Juni (April)">Krankmeldung</option><option value="b">x</option></select>
<button name="save_812">Krankmeldung April</button></form>
<table id="t-812"><tbody><tr><th scope="row">Krankmeldung Juni</th><td>krank</td></tr></tbody></table><div id="form-812-app"></div>
<script type="application/json" id="data-812">{"a": 1}</script><script src="/iserv/althaus-fm/forms/submissions/55?format=js"></script>
<script src="/iserv/althaus-fm/api/forms"></script><section id="form-812"><p>Krankmeldung April</p></section>
<a href="/iserv/althaus-fm/answers">Antworten</a>
%s%s<iframe src="/iserv/althaus-fm/forms/55/view"></iframe></body></html>
""" % (CARD % '<span class="badge bg-success">ausgefüllt</span>', CARD % '<span class="badge">offen Mia</span>')
SUBMISSIONS = """
<html><body><table id="submissions"><thead><tr><th>Formular</th><th>Kind</th><th>Ausgefüllt am</th></tr></thead>
<tbody><tr><td><a href="/iserv/althaus-fm/forms/submissions/55">Allergien</a></td><td>Mia Musterkind</td><td>22.11.2026</td></tr></tbody></table>
<a href="/iserv/althaus-fm/forms/submissions/archive">Archiv</a><a href="/iserv/althaus-fm/forms/request">Meine Anträge</a></body></html>
"""
FORM_SCRIPT = (200, {"Content-Type": "application/javascript"}, b'fetch("/iserv/althaus-fm/forms/submissions/all");axios.get("/iserv/althaus-fm/api/forms/list")')


def form_answers(**changed):
    answers = {
        "/iserv/": nav(BASE),
        BASE: html_answer(LANDING),
        BASE + "/submissions": html_answer(SUBMISSIONS),
        BASE + "/request": html_answer("<html><body><h1>Meine Anträge</h1></body></html>"),
        "/iserv/althaus-fm/static/js/forms.js": FORM_SCRIPT,
        "/iserv/althaus-fm/forms/submissions/all": json_answer([{"answer": "Nussallergie"}]),
        "/iserv/althaus-fm/api/forms/list": json_answer([{"answer": "Nussallergie"}]),
    }
    answers.update(changed)
    return {SCHOOL_ONE_URL + path: answer for path, answer in answers.items()}


def module_requests(sent):
    return [path for path in sent if path.startswith("/iserv/althaus-fm") and "/static/" not in path]


def test_only_the_form_list_and_the_two_lists_beside_it_are_read():
    lines, sent, _ = structure(form_answers(), ROW)
    assert module_requests(sent) == [BASE, BASE + "/submissions", BASE + "/request"]
    assert "- Table headers: Formular | Kind | " in "\n".join(lines)


def test_the_cards_show_state_deadline_and_links_without_any_text_of_the_forms():
    lines, _, _ = structure(form_answers(), ROW)
    cards = [line for line in lines if line.startswith("- Card")]
    assert cards[0] == "- Cards: 2"
    assert "'ausgefuellt'" in cards[1] and "'offen <word>'" in cards[2]
    assert "(date)" in cards[1] and "(number)" in cards[1] and cards[1].endswith("dates 1")
    assert "/participate" in cards[1]
    assert "div.card" in cards[1] and "h3.card" in cards[1]
    assert "- Scripts not read: 2 outside the static files" in lines
    assert any(line.startswith("- Form: ") and "(post)" in line for line in lines)
    assert any("select, options 2" in line for line in lines)
    assert_private(lines, ("mia", "musterkind", "allergien", "nussallergie", "krankmeldung", "juni", "april", "krank", "7b", "812", "2026-11-22", "22.11"))


@pytest.mark.parametrize(
    "target, followed",
    [
        ("/iserv/althaus-fm/forms", True),
        ("/iserv/althaus-fm/forms/812/participate", False),
        ("/iserv/althaus-fm/forms/submissions/55", False),
        ("/iserv/althaus-fm/55", False),
        ("/iserv/althaus-fm/participate", False),
        ("/iserv/althaus-fm/forms?submission=55", False),
    ],
)
def test_a_menu_link_that_leads_on_to_a_form_or_a_submission_is_not_followed(target, followed):
    moved = (302, {"Location": SCHOOL_ONE_URL + target}, b"")
    answers = form_answers(**{"/iserv/": nav("/iserv/althaus-fm/"), "/iserv/althaus-fm/": moved})
    answers.setdefault(SCHOOL_ONE_URL + target, html_answer("<html><body>Nussallergie</body></html>"))
    lines, sent, _ = structure(answers, ROW)
    assert (target in sent) is followed
    assert any("not a list page" in line for line in lines) is not followed


def test_a_script_redirect_to_another_host_is_not_followed():
    page = html_answer('<html><script>location.href="https://pay.other.example/x"</script></html>')
    lines, sent, _ = structure(form_answers(**{BASE: page}), ROW)
    assert not [path for path in sent if "other.example" in path]
    assert any(line.startswith("- Client redirect:") and line.endswith("not followed") for line in lines)


def test_a_redirect_to_another_host_is_not_followed():
    moved = (302, {"Location": "https://pay.other.example/home"}, b"")
    lines, sent, _ = structure(form_answers(**{BASE: moved}), ROW)
    assert not [path for path in sent if "other.example" in path]
    assert "- Redirect: to another host, not followed" in lines


@pytest.mark.parametrize("link", ["/forms/812/participate", "/forms/submissions/55"])
def test_a_start_page_link_to_a_form_or_a_submission_is_never_the_way_in(link):
    closed = "/iserv/althaus-fm" + link
    answers = form_answers(**{"/iserv/": nav(closed), "/iserv/althaus-fm/": html_answer("<html><body>Start</body></html>")})
    answers[SCHOOL_ONE_URL + closed] = html_answer("<html><body>Nussallergie</body></html>")
    _lines, sent, _ = structure(answers, ROW)
    assert module_requests(sent) == ["/iserv/althaus-fm/"]
    assert reportcrawl.menu_paths_by_segment([closed]) == {}


def test_numbers_in_class_and_data_names_are_masked():
    card = '<div class="card form-812"><span class="badge badge-55" data-form-812="1">offen</span></div>'
    shown = "\n".join(reportexplore.card_lines(card, SCHOOL_ONE_URL + BASE, menu_shape))
    assert "812" not in shown and "55" not in shown


@pytest.mark.parametrize(
    "path, read",
    [
        ("/iserv/althaus-fm/forms/submissions", True),
        ("/iserv/althaus-fm/forms/my-submissions/", True),
        ("/iserv/althaus-fm/forms/request", True),
        ("/iserv/althaus-fm/forms", False),
        ("/iserv/althaus-fm/forms/", False),
        ("/iserv/althaus-fm/other/submissions", False),
        ("/iserv/althaus-fm/forms/submissions/55", False),
        ("/iserv/althaus-fm/forms/Submissions", False),
        ("/iserv/althaus-fm/forms/%2e%2e", False),
        ("/iserv/althaus-fm/forms/sub%2Fmissions", False),
        ("/iserv/althaus-fm/forms/../submissions", False),
        ("/iserv/althaus-fm/forms/participate", False),
        ("/iserv/althaus-fm/forms/fill-in", False),
        ("/iserv/mail/forms", False),
    ],
)
def test_a_list_lies_directly_beside_the_start_page_and_is_a_plain_word(path, read):
    rule = reportexplore.RULES["althaus-fm"]
    assert reportexplore.list_beside(path, BASE, ("/iserv/althaus-fm/",), rule, "Meine  Anträge") is read
    assert reportexplore.list_beside(path, BASE, ("/iserv/althaus-fm/",), rule, "Meine Abgaben (3)") is read


def test_a_plain_word_without_the_name_of_a_list_is_not_read():
    rule = reportexplore.RULES["althaus-fm"]
    assert reportexplore.list_beside(BASE + "/klassenfahrt", BASE, ("/iserv/althaus-fm/",), rule, "Klassenfahrt") is False
    assert reportexplore.list_beside(BASE + "/request", BASE, ("/iserv/althaus-fm/",), rule, "") is True


def test_no_interface_of_the_forms_is_ever_asked():
    scope = reportcrawl.module_scope("/iserv/althaus-fm/")
    endpoints = {("GET", "/iserv/althaus-fm/forms/submissions/all", "a.js"), ("GET", "/iserv/althaus-fm/api/forms/list", "a.js")}
    assert reportcrawl._api_targets(endpoints, "/iserv/althaus-fm/", scope, ["/iserv/althaus-fm/"]) == ([], [])


def test_more_cards_than_the_limit_are_counted():
    html = "<html><body>%s</body></html>" % ('<div class="card">x</div>' * 10)
    lines = reportexplore.card_lines(html, SCHOOL_ONE_URL + BASE, menu_shape)
    assert lines[0] == "- Cards: 10"
    assert lines[-1] == "- Cards skipped: 2 beyond the limit of 8"
