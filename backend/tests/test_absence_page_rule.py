from datetime import date, timedelta

import pytest

from app import diagnostics, modules
from app.absence_service import OLDER_SOURCE, SOURCE_MOVED_KEY, SickNoteNotFoundError, attach_school_app_entries
from app.iserv.errors import DataError, OutageError
from app.refusals import Refusals
from tests.support import Response
from tests.test_older_absences import CHILDREN, GERMAN_PAGE, SCHOOL, START_PAGE, OlderClient, older_service

PAGE = modules.SCHOOL_APP_ABSENCE_PAGE_PATH
SCHOOL_APP_LINK = '<a href="/iserv/dsa-absences/absence-parents">Abwesenheiten</a>'


def menu(*links):
    return "<html><body><nav>%s</nav></body></html>" % "".join(links)


def school(page=403, older=200, api=200, html=GERMAN_PAGE, calls=None):
    def fetch(path, params=None):
        if calls is not None:
            calls.append(path)
        if path.startswith(modules.DSA_API):
            status = api
        else:
            status = {PAGE: page, modules.OLDER_ABSENCE_PATH: older}.get(path, 200)
        if status is None:
            raise OSError("down")
        return Response(status, SCHOOL + path, html if path == modules.OLDER_ABSENCE_PATH else "")

    return fetch


@pytest.mark.parametrize("status", [403, 404])
def test_a_school_that_refuses_the_school_app_page_and_links_only_the_older_page_reads_the_older_page(status):
    registry = modules.detect(START_PAGE, school(page=status), None)
    assert modules.older_absences(registry) is True
    assert modules.school_app_absences(registry) is True
    assert modules.available(registry, modules.ABSENCES) is True


@pytest.mark.parametrize(
    "start, answers",
    [
        (START_PAGE, {"page": 200}),
        (START_PAGE, {"page": 500}),
        (START_PAGE, {"page": None}),
        (START_PAGE, {"page": 401}),
        (START_PAGE, {"older": 403}),
        (START_PAGE, {"older": 500}),
        (START_PAGE, {"html": "<html><body>Start</body></html>"}),
        (START_PAGE, {"html": '<table id="crud-table"><tr><th>Foo</th></tr><tr><td>a</td></tr></table>'}),
        (menu(SCHOOL_APP_LINK), {"page": 200}),
    ],
)
def test_in_every_other_case_reports_stay_with_the_school_app(start, answers):
    registry = modules.detect(start, school(**answers), None)
    assert modules.older_absences(registry) is False
    assert modules.school_app_absences(registry) is True


def test_a_page_that_leads_to_the_sign_in_is_no_refusal():
    def fetch(path, params=None):
        if path == PAGE:
            return Response(200, SCHOOL + "/iserv/auth/login", "")
        return school()(path, params)

    assert modules.older_absences(modules.detect(START_PAGE, fetch, None)) is False


LINKS = (
    START_PAGE,
    "",
    menu('<a href="/iserv/news/">News</a>'),
    menu('<a href="/iserv/absence/">Alt</a>', SCHOOL_APP_LINK),
    menu('<a href="/iserv/absence/">Alt</a>', '<a href="/iserv/dieschulapp/pinboard">Aushang</a>'),
)


@pytest.mark.parametrize("start", LINKS)
def test_no_link_on_the_start_page_changes_the_choice(start):
    assert modules.older_absences(modules.detect(start, school(), None)) is True
    earlier = modules.detect(START_PAGE, school(), None)
    assert modules.older_absences(modules.detect(start, school(), earlier)) is True
    assert modules.older_absences(modules.detect(start, school(page=200), None)) is False


def test_the_older_list_is_not_asked_while_the_school_app_page_is_served():
    calls = []
    modules.detect(START_PAGE, school(page=200, calls=calls), None)
    assert modules.OLDER_ABSENCE_PATH not in calls


@pytest.mark.parametrize("page", [200, 403, 404, 500])
def test_a_refusing_interface_leads_to_the_linked_older_page_whatever_the_page_answers(page):
    registry = modules.detect(START_PAGE, school(page=page, api=403), None)
    assert modules.absence_choice(registry) == modules.CHOICE_OLDER
    assert modules.school_app_absences(registry) is False


@pytest.mark.parametrize("start, answers", [(START_PAGE, {"api": None}), (START_PAGE, {"page": None}), (START_PAGE, {"older": 500}), (START_PAGE, {"older": 403}), (START_PAGE, {"html": "<p>Wartung</p>"}), ("", {})])
def test_a_failing_read_keeps_the_earlier_choice(start, answers):
    earlier = modules.detect(START_PAGE, school(), None)
    later = modules.detect(start, school(**answers), earlier)
    assert modules.older_absences(later) is True
    assert modules.school_app_absences(later) is True


class Checks:
    def __init__(self, start=START_PAGE, **answers):
        self.now = 1_791_000_000
        self.ledger = Refusals(lambda: self.now)
        self.calls = []
        self.registry = None
        self.check(start, 0, **answers)

    def check(self, start=START_PAGE, minutes=30, **answers):
        self.now += minutes * 60
        self.registry = modules.detect(
            start, school(calls=self.calls, **answers), self.registry, clock=lambda: self.now, ledger=self.ledger
        )
        return modules.absence_choice(self.registry)


SCHOOL_MENU = menu(SCHOOL_APP_LINK)
BOTH_MENU = menu(SCHOOL_APP_LINK, '<a href="/iserv/absence/">Alt</a>')
SERVED = {"page": 200}


@pytest.mark.parametrize("start", [SCHOOL_MENU, BOTH_MENU, START_PAGE])
@pytest.mark.parametrize("slip", [{"page": 200, "api": 403}, {"page": 403}, {"page": 404}, {"page": 403, "api": 403}, {"page": 500, "api": None}])
def test_one_odd_answer_never_moves_a_school_app_school(start, slip):
    checks = Checks(start, **SERVED)
    checks.ledger.clear()
    assert checks.check(start, **slip) == modules.CHOICE_SCHOOL_APP
    assert checks.registry["modules"][modules.ABSENCES] is True
    assert checks.check(start, **SERVED) == modules.CHOICE_SCHOOL_APP
    assert checks.registry[modules.CHOICE_FIELD]["pending"] == ""


@pytest.mark.parametrize("start", [START_PAGE, "", menu('<a href="/iserv/news/">News</a>')])
@pytest.mark.parametrize("slip", [{"page": 200}, {"api": 403}, {"api": 403, "older": 403}, {"older": 404}, {"html": "<p>Wartung</p>"}, {"api": None}])
def test_one_odd_answer_never_moves_a_school_on_the_older_page(start, slip):
    checks = Checks()
    checks.ledger.clear()
    assert checks.check(start, **slip) == modules.CHOICE_BESIDE
    assert checks.check() == modules.CHOICE_BESIDE


def test_a_school_with_only_the_older_page_survives_a_start_page_without_its_link_and_a_sign_in_page():
    checks = Checks(api=403)
    assert checks.check(menu('<a href="/iserv/news/">News</a>'), api=403) == modules.CHOICE_OLDER
    assert checks.check(api=403, html="<p>Anmelden</p>") == modules.CHOICE_OLDER


@pytest.mark.parametrize(
    "first, then, choice",
    [
        (SERVED, {"page": 403}, modules.CHOICE_BESIDE),
        (SERVED, {"page": 200, "api": 403}, modules.CHOICE_OLDER),
        ({}, SERVED, modules.CHOICE_SCHOOL_APP),
        ({}, {"api": 403}, modules.CHOICE_OLDER),
        ({"api": 403}, {"api": 403, "older": 404}, modules.CHOICE_NONE),
    ],
)
def test_a_change_counts_once_a_later_check_confirms_it(first, then, choice):
    checks = Checks(**first)
    before = modules.absence_choice(checks.registry)
    checks.ledger.clear()
    assert checks.check(**then) == before
    assert checks.check(minutes=1, **then) == before
    assert checks.check(**then) == choice


def test_the_older_page_is_left_for_a_refusing_school_app_only_after_days():
    checks = Checks()
    assert checks.check(older=404) == modules.CHOICE_BESIDE
    assert checks.check(minutes=24 * 60, older=404) == modules.CHOICE_BESIDE
    assert checks.check(minutes=3 * 24 * 60, older=404) == modules.CHOICE_SCHOOL_APP


def test_a_failing_older_list_at_the_first_check_is_asked_again_at_the_next_ones():
    checks = Checks(older=500)
    assert modules.absence_choice(checks.registry) == modules.CHOICE_SCHOOL_APP
    assert checks.check(older=403) == modules.CHOICE_SCHOOL_APP
    checks.check()
    assert checks.check() == modules.CHOICE_BESIDE


DAY_AND_MORE = 25 * 60


def test_settled_answers_rest_for_a_day_once_the_choice_is_a_day_old():
    for start, answers, older_asked in ((START_PAGE, SERVED, 0), (SCHOOL_MENU, {"older": 404}, 1)):
        checks = Checks(start, **answers)
        checks.check(start, minutes=DAY_AND_MORE, **answers)
        checks.calls.clear()
        checks.ledger.clear()
        for _ in range(5):
            checks.check(start, **answers)
        assert checks.calls.count(PAGE) == 1
        assert checks.calls.count(modules.OLDER_ABSENCE_PATH) == older_asked


@pytest.mark.parametrize("start, moved", [(SCHOOL_MENU, modules.CHOICE_NONE), (BOTH_MENU, modules.CHOICE_OLDER)])
def test_a_school_app_that_answers_again_after_two_refusals_is_back_soon(start, moved):
    checks = Checks(start, **SERVED)
    checks.check(start, api=403, **SERVED)
    assert checks.check(start, api=403, **SERVED) == moved
    checks.check(start, **SERVED)
    assert checks.check(start, **SERVED) == modules.CHOICE_SCHOOL_APP


@pytest.mark.parametrize("first", [{"api": 403, "page": 200}, {"page": 403}])
def test_a_first_choice_made_on_one_odd_answer_is_corrected_soon(first):
    checks = Checks(BOTH_MENU, **first)
    checks.check(BOTH_MENU, **SERVED)
    assert checks.check(BOTH_MENU, **SERVED) == modules.CHOICE_SCHOOL_APP


def test_an_unclear_answer_in_between_does_not_restart_the_wait():
    checks = Checks()
    checks.check(older=404)
    for _ in range(3):
        checks.check(minutes=23 * 60, older=404)
        checks.check(minutes=60, api=None)
    assert checks.check(older=404) == modules.CHOICE_SCHOOL_APP


def test_an_older_page_that_leads_to_the_start_page_counts_as_gone():
    def fetch(path, params=None):
        if path == modules.OLDER_ABSENCE_PATH:
            return Response(200, SCHOOL + "/iserv/", "<p>Start</p>")
        return school(api=403)(path, params)

    assert modules.absence_choice(modules.detect(START_PAGE, fetch, None)) == modules.CHOICE_NONE


def test_both_older_choices_count_as_the_same_direction():
    checks = Checks(**SERVED)
    checks.ledger.clear()
    assert checks.check(page=403) == modules.CHOICE_SCHOOL_APP
    assert checks.check(page=403, api=403) == modules.CHOICE_OLDER


def test_a_clock_set_back_does_not_stop_the_confirmation():
    checks = Checks(**SERVED)
    checks.ledger.clear()
    checks.check(page=403)
    checks.check(minutes=-60 * 24 * 10, page=403)
    assert checks.check(page=403) == modules.CHOICE_BESIDE


def test_a_stored_registry_without_a_choice_keeps_what_it_meant():
    for answers, choice in (({"api": 403}, modules.CHOICE_OLDER), (SERVED, modules.CHOICE_SCHOOL_APP)):
        stored = modules.detect(START_PAGE, school(**answers), None)
        stored.pop(modules.CHOICE_FIELD)
        assert modules.absence_choice(stored) == choice


class BothClient(OlderClient):
    def fetch(self, path, params=None):
        if path.startswith(modules.DSA_API):
            self.calls.append(path)
            return Response(200, self.url + path, "")
        if path == PAGE:
            self.calls.append(path)
            return Response(403, self.url + path)
        return super().fetch(path, params)


DAY = (date.today() - timedelta(days=2)).isoformat()
STUDENTS = [{"id": 71, "name": "Mia Muster"}, {"id": 99, "name": "Someone Else"}]


class SchoolApp:
    def __init__(self, failure=None):
        self.failure = failure
        self.deleted = []
        self.sent = []

    def sick_note_children_or_raise(self):
        if self.failure:
            raise self.failure
        return STUDENTS

    def sick_note_children(self):
        return STUDENTS

    def school_settings_or_raise(self):
        return {"requestToSchools_studentAbsence_isActive": True}

    def school_settings(self):
        return {}

    def sick_notes(self, since=None):
        return [
            {"id": 501, "sickUser": 71, "sickFromDate": DAY, "sickTillDate": DAY},
            {"id": 502, "sickUser": 99, "sickFromDate": DAY, "sickTillDate": DAY},
        ]

    def user_requests(self, path, student_id=None):
        return []

    def user_requests_or_raise(self, path, student_id=None):
        return [{"id": 7}]

    def delete_entry(self, path):
        self.deleted.append(path)
        return Response(204, SCHOOL + path)

    def send_request(self, request):
        self.sent.append(request)
        return Response(200, SCHOOL)


def both_service(tmp_path, monkeypatch, failure=None, children=CHILDREN):
    service, connection, _clients = older_service(tmp_path, children=children, client_class=BothClient)
    assert modules.older_absences(connection.modules()) is True
    app = SchoolApp(failure)
    monkeypatch.setattr(connection, "_dsa", lambda: app)
    return service, connection, app


class Asked:
    def __init__(self, connection, monkeypatch, answers):
        self.answers = list(answers)
        monkeypatch.setattr(connection._absences(), "older_source", lambda: self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])


def school_app_entries(overview):
    return [entry for entry in overview["entries"] if not str(entry["id"]).startswith("older:")]


def test_reports_sent_through_the_school_app_before_stay_in_the_list(tmp_path, monkeypatch):
    service, connection, _app = both_service(tmp_path, monkeypatch)
    overview = service.absences_overview(connection.id)
    assert overview["source"] == OLDER_SOURCE
    assert [entry["id"] for entry in overview["entries"] if str(entry["id"]).startswith("older:")] == ["older:482", "older:481"]
    shown = school_app_entries(overview)
    assert [(entry["id"], entry["kind"], entry["student_id"]) for entry in shown] == [(501, "sick", "c-mia")]
    assert overview["withheld"] == 2


def test_when_the_school_app_list_fails_the_remembered_reports_are_shown(tmp_path, monkeypatch):
    service, connection, app = both_service(tmp_path, monkeypatch)
    service.absences_overview(connection.id)
    app.failure = DataError("down")
    shown = school_app_entries(service.absences_overview(connection.id))
    assert [(entry["id"], entry["student_id"], entry["from_history"]) for entry in shown] == [(501, "c-mia", True)]
    app.failure = None
    monkeypatch.setattr(app, "sick_note_children_or_raise", lambda: [])
    assert [entry["id"] for entry in school_app_entries(service.absences_overview(connection.id))] == [501]
    monkeypatch.setattr(connection._absences(), "school_app_answers", lambda: False)
    assert [entry["id"] for entry in school_app_entries(service.absences_overview(connection.id))] == [501]


def test_an_outage_of_the_school_app_still_shows_the_older_list(tmp_path, monkeypatch):
    service, connection, _app = both_service(tmp_path, monkeypatch, OutageError("down"))
    overview = service.absences_overview(connection.id)
    assert [entry["id"] for entry in overview["entries"]] == ["older:482", "older:481"]


def test_a_form_of_the_school_app_still_open_during_the_move_sends_nothing(tmp_path, monkeypatch):
    service, connection, app = both_service(tmp_path, monkeypatch)
    result = service.report_absence(connection.id, {"type": "sick", "student_id": 71, "from_date": DAY, "till_date": DAY})
    assert result["ok"] is False and result["message_key"] == SOURCE_MOVED_KEY and result["moved"] is True
    assert app.sent == []


def test_the_choice_is_read_after_the_sign_in_and_again_right_before_sending(tmp_path, monkeypatch):
    service, connection, app = both_service(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "sick_notes_or_raise", lambda since=None: [], raising=False)
    monkeypatch.setattr(app, "lesson_slots", lambda: [], raising=False)
    Asked(connection, monkeypatch, [False, False, True])
    payload = {"type": "sick", "student_id": 71, "day_from": "today", "day_till": "today"}
    result = service.report_absence(connection.id, payload)
    assert result["message_key"] == SOURCE_MOVED_KEY
    assert app.sent == []


def test_a_form_of_the_older_page_is_not_sent_to_the_school_app(tmp_path, monkeypatch):
    service, connection, app = both_service(tmp_path, monkeypatch)
    Asked(connection, monkeypatch, [False])
    result = service.report_absence(connection.id, {"type": "absence", "student_id": "c-mia", "from_date": DAY, "till_date": DAY})
    assert result["message_key"] == SOURCE_MOVED_KEY
    assert app.sent == []


def test_an_earlier_school_app_request_is_withdrawn_in_the_school_app(tmp_path, monkeypatch):
    service, connection, app = both_service(tmp_path, monkeypatch)
    assert service.delete_absence(connection.id, {"type": "leave", "id": 7, "target": ""})["ok"] is True
    assert len(app.deleted) == 1
    older = service.delete_absence(connection.id, {"type": "absence", "id": "older:481"})
    assert older["ok"] is False
    assert len(app.deleted) == 1


def test_the_sick_note_document_of_an_earlier_report_is_still_served(tmp_path, monkeypatch):
    service, connection, _app = both_service(tmp_path, monkeypatch)
    content, _name = service.sick_note_pdf(connection.id, 501)
    assert content.startswith(b"%PDF")
    with pytest.raises(SickNoteNotFoundError):
        service.sick_note_pdf(connection.id, 777)


def test_the_child_list_keeps_the_school_app_as_its_source(tmp_path, monkeypatch):
    _service, connection, _app = both_service(tmp_path, monkeypatch)
    assert connection._child_service._school_app_absences() is True
    assert [child["child_id"] for child in connection._child_service._children_from_school_app()] == ["71", "99"]


def test_an_entry_is_attached_only_to_a_profile_with_the_same_name():
    twins = [{"child_id": "a", "name": "Mia Muster"}, {"child_id": "71", "name": "Mia Muster"}]
    entries = [{"id": 1, "student_id": 71}]
    names = {"71": "Mia Muster"}
    assert attach_school_app_entries(entries, names, twins) == ([{"id": 1, "student_id": "71"}], 0)
    assert attach_school_app_entries(entries, names, [dict(twins[0]), dict(twins[0], child_id="b")]) == ([], 1)
    assert attach_school_app_entries(entries, names, [{"child_id": "71", "name": "Tom Beispiel"}]) == ([], 1)
    assert attach_school_app_entries(entries, {}, CHILDREN) == ([], 1)


def test_the_report_names_the_absences_source_and_the_answer_behind_it():
    def fact(**answers):
        return diagnostics.absences_source_fact(modules.normalize(modules.detect(START_PAGE, school(**answers), None)))

    assert fact() == "older_beside_school_app, school app page 403"
    assert fact(page=200) == "school_app, school app page 200"
    assert fact(page=500) == "school_app, school app page 500"
    assert fact(page=None) == "school_app, school app page no answer"
    assert fact(api=403, older=403) == "none, school app page not asked"


def test_a_running_request_that_left_the_history_still_names_its_child(tmp_path, monkeypatch):
    service, connection, app = both_service(tmp_path, monkeypatch)
    long_ago = (date.today() - timedelta(days=60)).isoformat()
    monkeypatch.setattr(app, "sick_notes", lambda since=None: [{"id": 601, "sickUser": 71, "sickFromDate": long_ago, "sickTillDate": long_ago}])
    assert [entry["id"] for entry in school_app_entries(service.absences_overview(connection.id))] == [601]
