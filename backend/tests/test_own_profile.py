import json
import logging
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import diagnostics, feed, integration, modules
from app.cancellations import CancellationRegistry
from app.iserv.dsa import CHILDREN_FIELDS, parse_own_account
from app.iserv.errors import DataError, OutageError
from app.marks import MarkRegistry
from app.own_profile import ACCOUNT_SECONDS, EMPTY_REST_SECONDS, OWN_PROFILE_REFUSED_KEY, OwnProfile
from app.poller import Poller, save_owned_config
from app.server import create_app
from app.service import IServService
from app.store import Store
from app.subscriptions import SubscriptionError, SubscriptionRegistry
from app.wizard import Wizard
from tests.own_account_school import (
    ACCOUNT_AS_STUDENT,
    ACCOUNT_ID,
    LINKED_CHILD,
    OWN_ID,
    OWN_NAME,
    PARALLEL_WEEK,
    OwnAccountSchool,
)
from tests.support import add_school
from tests.time_table_school import SCHOOL_APP_REGULAR, TimeTableSchool, client_factory

WEDNESDAY = date(2026, 9, 9)
NOW_EPOCH = 1_788_969_600.0
EMPTY_WEEK = ((), ())


class Clock:
    def __init__(self):
        self.now = NOW_EPOCH

    def __call__(self):
        return self.now


class NoHolidays:
    def range_info(self, *args, **kwargs):
        return {"status": "ok", "days": {}, "periods": []}


class Home:
    def __init__(self, tmp_path, school, children=()):
        self.school = school
        self.store = Store(tmp_path / "data")
        self.clock = Clock()
        self.id = add_school(self.store, "https://school.example", children=[dict(child) for child in children], holiday_region="NI")
        self.service = IServService(self.store, client_factory=client_factory(school))
        self.pushes = []
        self.restart()

    def restart(self):
        self.service = IServService(self.store, client_factory=client_factory(self.school))
        self.connection.clock = self.clock

    @property
    def connection(self):
        return self.service.connection(self.id)

    @property
    def key(self):
        return f"{self.id}:{OWN_ID}"

    @property
    def stored(self):
        return self.store.connection(self.id)["children"]

    def poll(self):
        notifiers = {
            name: lambda _name, message, event=name: self.pushes.append((event, message)) or True
            for name in ("timetable", "letters", "pinboard", "conferences", "absences")
        }
        poller = Poller(self.service, store=self.store, clock=self.clock, notifiers=notifiers, registry=SubscriptionRegistry(self.store))
        return poller.poll_once()

    def api(self):
        return TestClient(create_app(self.service, wizard=Wizard(self.store, None), ingress_only=False, calendar_warmer=lambda key: None))


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path, OwnAccountSchool())


def ids(children):
    return [child["child_id"] for child in children]


def test_an_account_without_a_child_gets_its_own_profile_from_its_own_timetable(home):
    listed = home.service.children()
    assert listed == [
        {
            "child_id": OWN_ID,
            "key": home.key,
            "own_profile": True,
            "name": OWN_NAME,
            "class_name": "6B",
            "class_full": "",
            "class_code": "",
            "student_id": None,
            "connection_id": home.id,
            "school": "school.example",
        }
    ]
    assert home.stored == [{"child_id": OWN_ID, "own_profile": True, "name": OWN_NAME, "class_name": "6B"}]
    assert home.connection.child_list_state() == "listed"


def test_the_own_timetable_is_read_with_the_courses_of_the_account_and_shows_substitutions(home):
    home.service.children()
    week = home.service.timetable(home.key, reference=WEDNESDAY)
    assert week["source"] == "school-app"
    assert len(week["lessons"]) > 8
    assert {lesson["change_kind"] for lesson in week["lessons"]} > {""}
    assert {params["filterBy"] for params in home.school.plan_reads()} == {"courseSubject.course:in(7001)"}
    assert home.school.paths("/iserv/time-table/data") == []


@pytest.mark.parametrize("change", [
    dict(account_status=403),
    dict(account_status=500),
    dict(plan_status=403, menu=("dsa-timetable/timetable",)),
    dict(plan_status=500),
    dict(school_week=EMPTY_WEEK),
    dict(courses=[]),
    dict(released=False, menu=("dsa-timetable/timetable",)),
    dict(roles=[]),
    dict(roles=["teacher"]),
    dict(roles=["student", "ROLE_TEACHER"]),
    dict(roles=[{"name": "Lehrkraft"}]),
])
def test_without_positive_evidence_no_profile_appears(tmp_path, change):
    home = Home(tmp_path, OwnAccountSchool())
    for name, value in change.items():
        setattr(home.school, name, value)
    assert home.service.children() == []
    home.poll()
    assert home.stored == []
    assert home.connection.modules()["modules"][modules.ABSENCES] is True


def test_an_unreadable_child_list_creates_nothing_even_with_a_timetable(tmp_path):
    home = Home(tmp_path, OwnAccountSchool())
    home.school.selection_status = 500
    with pytest.raises(DataError):
        home.service.children()
    assert home.stored == []
    assert home.school.own_reads() == []


def test_a_child_in_the_answer_of_the_account_itself_creates_nothing(home):
    original = home.connection._child_service._children_from_school_account
    home.school.link()
    home.connection._child_service._children_from_school_account = lambda: []
    assert home.service.children() == []
    home.connection._child_service._children_from_school_account = original
    assert ids(home.service.children()) == ["500001"]


def test_an_account_without_a_timetable_is_not_asked_again_at_every_poll(tmp_path):
    home = Home(tmp_path, OwnAccountSchool(week=EMPTY_WEEK))
    home.service.children()
    reads = len(home.school.own_reads()), len(home.school.plan_reads())
    home.clock.now += 1800
    home.service.children()
    assert (len(home.school.own_reads()), len(home.school.plan_reads())) == reads
    home.school.school_week = (SCHOOL_APP_REGULAR, SCHOOL_APP_REGULAR)
    home.clock.now += EMPTY_REST_SECONDS
    assert ids(home.service.children()) == [OWN_ID]


def test_checking_the_modules_again_looks_for_the_timetable_at_once(tmp_path):
    home = Home(tmp_path, OwnAccountSchool(week=EMPTY_WEEK))
    home.service.children()
    home.school.school_week = (SCHOOL_APP_REGULAR, SCHOOL_APP_REGULAR)
    home.service.recheck_modules(home.id)
    assert ids(home.service.children()) == [OWN_ID]


def test_holidays_and_an_empty_week_keep_the_profile(home):
    home.service.children()
    home.school.school_week = EMPTY_WEEK
    home.clock.now += EMPTY_REST_SECONDS
    assert ids(home.service.children()) == [OWN_ID]
    assert home.service.timetable(home.key, reference=WEDNESDAY)["no_lessons"] is True
    home.school.courses = []
    for _ in range(2):
        home.clock.now += ACCOUNT_SECONDS + 1
        assert home.service.timetable(home.key, reference=WEDNESDAY)["no_lessons"] is True
    home.restart()
    assert ids(home.service.children()) == [OWN_ID]


@pytest.mark.parametrize("failure", [dict(down=True), dict(account_status=403, plan_status=403), dict(selection_status=500), dict(plan_status=500)])
def test_an_outage_neither_removes_nor_renames_the_profile(home, failure):
    home.poll()
    before = home.stored
    for name, value in failure.items():
        setattr(home.school, name, value)
    home.restart()
    home.poll()
    home.clock.now += 3600
    home.poll()
    assert home.stored == before
    for name in failure:
        setattr(home.school, name, False if name == "down" else 200)
    home.clock.now += 48 * 3600
    home.restart()
    home.poll()
    assert home.stored == before
    assert home.service.timetable(home.key, reference=WEDNESDAY)["no_lessons"] is False


def test_the_account_itself_in_the_report_list_is_not_a_linked_child(home):
    home.poll()
    home.school.selection = [ACCOUNT_AS_STUDENT]
    home.poll()
    assert ids(home.stored) == [OWN_ID]
    home.school.selection = [ACCOUNT_AS_STUDENT, {"id": 500001, "displayname": "Muster Kim"}]
    home.poll()
    assert ids(home.stored) == ["500001"]


def exam_day():
    return (date.today() + timedelta(days=3)).isoformat()


def fill_with_everything(home):
    SubscriptionRegistry(home.store).create(home.key, ["timetable", "marks", "own_entries"])
    MarkRegistry(home.store).create(home.key, exam_day(), 1, "D", "Test")
    CancellationRegistry(home.store).create(home.key, exam_day(), 1, "D")
    home.service.save_course_filter(home.key, ["D|KLE"], ["D|KLE", "M|BRA"])
    home.service.timetable(home.key)

    def change(config):
        config["own_entries"] = [{"id": "one", "child": OWN_ID, "name": "Chor"}, {"id": "all", "child": "", "name": "Hort"}]

    home.connection.store.edit_config(change)
    home.poll()

    changes = [{"child_key": home.key, "at": "x"}, {"child_key": "deadbeef:1", "at": "y"}]
    home.store.save_integration_state(dict(home.store.load_integration_state(), changes=changes))


def files_naming_the_own_profile(home):
    return sorted(
        path.name for path in home.store.dir.rglob("*.json") if path.is_file() and OWN_ID in path.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("through", ["poll", "children"])
def test_a_child_linked_later_replaces_the_profile_without_leftovers(home, through):
    home.poll()
    fill_with_everything(home)
    assert len(files_naming_the_own_profile(home)) >= 5
    home.school.link()
    home.clock.now += 1800
    home.poll() if through == "poll" else home.service.children()
    assert home.stored == [{"child_id": "500001", "name": "Kim Muster", "class_name": "5A"}]
    assert files_naming_the_own_profile(home) == []
    assert home.store.load_integration_state()["changes"][-1]["child_key"] == "deadbeef:1"
    assert [entry["id"] for entry in home.store.connection(home.id)["own_entries"]] == ["all"]
    with pytest.raises(DataError):
        home.service.timetable(home.key)
    assert home.connection.modules()["modules"][modules.LETTERS] is True


def test_a_child_with_the_name_of_the_account_keeps_its_own_id(home):
    home.poll()
    fill_with_everything(home)
    home.school.link(dict(LINKED_CHILD, id=500777, forename="Noa", surname="Beispiel", displayname="Beispiel Noa"))
    home.service.children()
    assert ids(home.stored) == ["500777"]
    assert files_naming_the_own_profile(home) == []
    assert SubscriptionRegistry(home.store).list() == []


def test_a_poll_that_started_earlier_brings_nothing_back(home):
    home.poll()
    fill_with_everything(home)
    poller = Poller(home.service, store=home.store, clock=home.clock, registry=SubscriptionRegistry(home.store))
    original = home.connection.timetable

    def linked_meanwhile(child_id, reference=None, week_offset=0):
        week = original(child_id, reference, week_offset)
        home.connection.timetable = original
        home.school.link()
        home.service.children()
        return week

    home.connection.timetable = linked_meanwhile
    poller.poll_once()
    assert files_naming_the_own_profile(home) == []
    assert ids(home.stored) == ["500001"]


def test_a_household_with_a_child_is_asked_exactly_the_same(tmp_path, monkeypatch):
    for name in ("find", "child", "_read_account"):
        monkeypatch.setattr(OwnProfile, name, lambda *args: pytest.fail("the own profile is not looked for next to a child"))
    school = TimeTableSchool(school_lessons=True, slots=True, sick_notes=True)
    home = Home(tmp_path, school)
    home.poll()
    home.poll()
    asked = [params.get("fields") for params in school.paths("/iserv/dieschulapp/api/1.0/users/me") if params]
    assert set(asked) == {CHILDREN_FIELDS}
    assert home.stored == [{"child_id": "500001", "name": "Kim Muster", "class_name": "5A"}]
    assert "own_profile" not in json.dumps(home.service.children())


def test_a_child_stored_earlier_is_never_replaced_by_the_own_profile(tmp_path):
    home = Home(tmp_path, OwnAccountSchool(), children=[{"child_id": "500001", "name": "Kim Muster"}])
    assert home.service.children() == []
    assert ids(home.stored) == ["500001"]
    assert home.school.own_reads() == []


def account_view(home):
    client = home.api()
    letters = client.get("/api/letters").json()["letters"]
    absences = client.get(f"/api/absences?connection={home.id}").json()
    school = integration.build_schools(home.service, home.store)[0]
    shown = integration.build_school(home.store, NoHolidays(), int(NOW_EPOCH), home.id)
    return {
        "letters": sorted((entry["letter_id"], entry["recipient_id"]) for entry in letters),
        "absences": {key: absences.get(key) for key in ("children", "entries", "message_key")},
        "modules": home.service.modules_of(home.id)["modules"],
        "school_modules": school["modules"],
        "unread_letters": shown["unread_letters"],
        "unread_posts": shown["unread_posts"],
        "letter_keys": home.store.connection(home.id)["poll_state"].get("letter_keys"),
    }


def test_the_account_keeps_letters_and_absences_when_the_profile_appears(tmp_path):
    home = Home(tmp_path, OwnAccountSchool(week=EMPTY_WEEK))
    home.poll()
    before = account_view(home)
    assert home.stored == []
    assert before["letters"] and before["letter_keys"] and before["unread_letters"]["count"] > 0
    home.school.school_week = (SCHOOL_APP_REGULAR, SCHOOL_APP_REGULAR)
    home.clock.now += EMPTY_REST_SECONDS
    home.poll()
    assert ids(home.stored) == [OWN_ID]
    assert account_view(home) == before
    assert home.service.modules_of(home.id)["modules"][modules.LETTERS] is True


def test_letters_of_the_account_open_and_archive_as_before(home):
    home.service.children()
    client = home.api()
    letter = client.get("/api/letters").json()["letters"][0]
    body = {"connection_id": home.id, "letter_id": letter["letter_id"], "recipient_id": letter["recipient_id"]}
    for path in ("/api/letters/confirm", "/api/letters/archive"):
        assert client.post(path, json=body).json().get("message_key") != OWN_PROFILE_REFUSED_KEY
    assert any("parentletter/parent/show" in path or "parentletter" in path for path, _ in home.school.calls)


def test_the_poll_stores_no_absences_for_the_profile(home):
    home.poll()
    integration_seen = home.store.load_integration_state()
    home.store.save_integration_state(dict(integration_seen, last_request=int(NOW_EPOCH)))
    events = home.poll()
    assert not [event for event in events if event.get("error")]
    assert "absences" not in home.store.load_calendar_snapshot()["children"][home.key]


@pytest.mark.parametrize("own", [OWN_ID, "key", str(ACCOUNT_ID), ACCOUNT_ID, f" 0{ACCOUNT_ID} "])
def test_every_write_naming_the_profile_is_refused_without_asking_the_school(home, own):
    home.service.children()
    own = home.key if own == "key" else own
    client = home.api()
    home.school.calls.clear()
    school = {"connection_id": home.id}
    letter = dict(school, letter_id="1", recipient_id=own, text="x", request_id="r1", confirmed=True)
    requests = [
        ("/api/absences", dict(school, type="sick", student_id=own, day_from="today", day_till="today")),
        ("/api/absences", dict(school, type="absence", student_id=own)),
        ("/api/letters/confirm", letter),
        ("/api/letters/confirm", dict(letter, edit=True)),
        ("/api/letters/reply", letter),
        ("/api/letters/archive", letter),
        ("/api/letters/restore", letter),
        ("/api/messenger/room/teacher", dict(school, teacher="t", child_ids=[own])),
        ("/api/absences/delete", dict(school, type="leave", id="5", student_id=own)),
        ("/api/conferences/submit", dict(school, page="p", form="f", check="c", submit="s", values={"child": own}, confirmed=True)),
        ("/api/conferences/booking", dict(school, page="p", action="book", children=[own], confirmed=True)),
    ]
    for path, body in requests:
        answer = client.post(path, json=body).json()
        assert answer.get("ok") is False and answer["message_key"] == OWN_PROFILE_REFUSED_KEY, (path, answer)
    assert home.school.calls == [] and home.school.posts == []


def test_a_number_of_another_person_is_not_refused_as_the_profile(home):
    home.service.children()
    assert home.connection._child_service.names_own_profile("640001")
    for value in ("640002", "500001", None, "", True, "x"):
        assert not home.connection._child_service.names_own_profile(value)


def test_without_a_stored_profile_the_number_of_the_account_is_an_ordinary_student(tmp_path):
    home = Home(tmp_path, OwnAccountSchool())
    assert not home.connection._child_service.names_own_profile(str(ACCOUNT_ID))
    home.school.selection = [ACCOUNT_AS_STUDENT]
    home.service.children()
    assert ids(home.stored) == [str(ACCOUNT_ID)]
    assert not home.connection._child_service.names_own_profile(str(ACCOUNT_ID))


@pytest.mark.parametrize("status, where", [(429, "account_status"), (429, "plan_status"), (503, "account_status"), (503, "plan_status")])
def test_an_outage_of_the_optional_lookup_never_stops_the_poll(tmp_path, status, where):
    home = Home(tmp_path, OwnAccountSchool())
    setattr(home.school, where, status)
    events = home.poll()
    assert home.stored == []
    assert not [event for event in events if event.get("error")]
    state = home.store.load_integration_state()
    assert state["last_poll_ok"] is True and not integration.outage_backoff_active(home.store, home.id, int(home.clock.now))
    reads = len(home.school.own_reads())
    home.clock.now += 3000
    home.poll()
    assert len(home.school.own_reads()) == reads


def test_every_further_failure_lengthens_the_pause_up_to_six_hours(tmp_path):
    home = Home(tmp_path, OwnAccountSchool())
    home.school.account_status = 500
    asked = []
    for step in range(48):
        before = len(home.school.own_reads())
        home.service.children()
        if len(home.school.own_reads()) > before:
            asked.append(step / 2)
        home.clock.now += 1800
    assert asked == [0, 1, 3, 7, 13, 19]
    home.school.account_status = 200
    home.service.recheck_modules(home.id)
    assert ids(home.service.children()) == [OWN_ID]


def test_the_wait_the_school_asks_for_is_kept(tmp_path):
    home = Home(tmp_path, OwnAccountSchool())
    home.connection._child_service._own_profile._read_account = lambda: (_ for _ in ()).throw(OutageError("rate_limited", retry_after=9000))
    home.service.children()
    assert home.connection._child_service._own_profile._rest_until == home.clock.now + 9000


def test_name_and_class_follow_the_account_in_the_next_school_year(home):
    home.service.children()
    home.service.timetable(home.key)
    home.school.class_name = "07B"
    home.school.display_name = "Noa Neu"
    home.clock.now += ACCOUNT_SECONDS + 1
    home.service.timetable(home.key)
    assert home.stored == [{"child_id": OWN_ID, "own_profile": True, "name": "Noa Neu", "class_name": "7B"}]
    home.school.class_name = ""
    home.school.display_name = ""
    home.clock.now += ACCOUNT_SECONDS + 1
    home.service.timetable(home.key)
    assert home.stored[0]["class_name"] == "7B" and home.stored[0]["name"] == "Noa Beispiel"


@pytest.mark.parametrize("restarted", [False, True])
def test_one_answer_without_courses_does_not_empty_the_timetable(home, restarted):
    home.poll()
    SubscriptionRegistry(home.store).create(home.key, ["timetable"])
    home.clock.now = time.time()
    home.poll()

    def stored_lessons():
        weeks = home.store.load_calendar_snapshot()["children"][home.key]["weeks"]
        return sum(len(week["lessons"]) for week in weeks.values())

    full = stored_lessons()
    assert full
    if restarted:
        home.restart()
    home.school.courses = []
    home.clock.now += ACCOUNT_SECONDS + 1
    events = home.poll()
    assert stored_lessons() == full
    assert not [event for event in events or [] if "error" in event]
    home.clock.now += ACCOUNT_SECONDS + 1
    home.poll()
    assert stored_lessons() == 0
    home.school.courses = [{"id": 7001, "name": "06B"}]
    home.clock.now += ACCOUNT_SECONDS + 1
    home.poll()
    assert stored_lessons() == full


def test_late_writes_do_not_bring_a_gone_profile_back(home):
    home.service.children()
    connection = home.connection
    read = connection._timetable_payload

    def gone_meanwhile(*args):
        payload = read(*args)
        connection._timetable_payload = read
        home.school.link()
        home.service.children()
        return payload

    connection._timetable_payload = gone_meanwhile
    connection.timetable(OWN_ID)
    with pytest.raises(DataError):
        connection.save_course_filter(OWN_ID, ["D|KLE"], ["D|KLE"])
    integration.record_poll(home.store, int(NOW_EPOCH), True, changes=[{"child_key": home.key, "at": "x"}, {"child_key": f"{home.id}:500001", "at": "y"}])
    save_owned_config(connection.store, {"poll_state": {home.key: {"signature": "x"}, "letter_keys": []}})
    assert files_naming_the_own_profile(home) == []
    assert [entry["at"] for entry in home.store.load_integration_state()["changes"]] == ["y"]


@pytest.mark.parametrize("entry_still_stored", [True, False])
def test_another_login_takes_everything_of_the_old_profile_away(home, entry_still_stored):
    home.poll()
    fill_with_everything(home)
    if not entry_still_stored:
        home.store.update_connection(home.id, children=[])
    wizard = Wizard(home.store, None)
    state = {"connection_id": home.id, "school_url": "https://school.example"}
    home.store.save_secrets(home.id, dict(home.store.load_secrets(home.id), username="first"))
    wizard._stash_credentials(state, "first", "p")
    if entry_still_stored:
        assert files_naming_the_own_profile(home)
    wizard._stash_credentials(state, "second", "p")
    assert files_naming_the_own_profile(home) == []
    assert home.store.load_integration_state()["changes"][-1]["child_key"] == "deadbeef:1"
    assert [entry["id"] for entry in home.store.connection(home.id)["own_entries"]] == ["all"]


def test_the_profile_is_never_offered_in_an_absence_flow(home):
    home.service.children()
    assert home.connection._absences()._known_children() == []
    overview = home.service.absences_overview(home.id)
    assert not [child for child in overview["children"] if str(child["id"]).startswith("own:")]


def test_the_own_profile_is_no_child_for_a_conference_booking(home):
    home.service.children()
    assert home.connection._conference_service._known_profiles() == []


def test_a_calendar_subscription_offers_everything_but_absences(home):
    home.poll()
    client = home.api()
    made = client.post("/api/calendar/subscriptions", json={"child_key": home.key, "components": ["timetable", "marks"], "label": ""}).json()
    assert made["child_key"] == home.key
    for components in (["absences"], ["timetable", "absences"]):
        refused = client.post("/api/calendar/subscriptions", json={"child_key": home.key, "components": components, "label": ""})
        assert refused.status_code == 400 and refused.json()["message_key"] == "api.calendar.error.components"
    registry = SubscriptionRegistry(home.store)
    with pytest.raises(SubscriptionError):
        registry.update(registry.list()[0]["id"], components=["absences"])


def test_the_calendar_feed_carries_the_lessons_of_the_profile(home):
    home.clock.now = time.time()
    home.service.children()
    SubscriptionRegistry(home.store).create(home.key, ["timetable"])
    home.poll()
    entry = home.store.load_calendar_subscriptions()["subscriptions"][0]
    text = feed.build_feed(entry, home.store, NoHolidays(), integration.utc_moment(int(home.clock.now)))
    assert text.count("BEGIN:VEVENT") > 10
    assert "Noa" in text and "Beispiel" not in text
    old = feed.build_events(
        dict(entry, components=["absences"]), home.store.load_config(), home.store.load_calendar_snapshot(), {}, None, date.today(), int(home.clock.now)
    )
    assert old == []


def test_parallel_courses_can_be_chosen(tmp_path):
    home = Home(tmp_path, OwnAccountSchool(week=(PARALLEL_WEEK, PARALLEL_WEEK)))
    client = home.api()
    client.get("/api/children")
    before = home.service.timetable(home.key, reference=WEDNESDAY)
    assert before["courses"]["parallel"]
    listed = home.service.timetable_courses(home.key, reference=WEDNESDAY)
    keys = [course["key"] for course in listed["courses"]]
    assert keys == ["BIO|NEU", "D|KLE", "PHY|ALT", "REL|SON"]
    chosen = ["BIO|NEU", "D|KLE"]
    saved = client.post("/api/timetable/courses", json={"child": home.key, "chosen": chosen, "known": keys}).json()
    assert saved["ok"] is True
    subjects = {lesson["subject_code"] for lesson in home.service.timetable(home.key, reference=WEDNESDAY)["lessons"]}
    assert "BI" in subjects and not {"PH", "RE"} & subjects


def test_the_integration_sees_the_profile_without_letters_posts_and_absences(home):
    home.poll()
    home.store.save_integration_state(
        dict(home.store.load_integration_state(), schools={home.id: {"posts": [{"title": "Fund", "id": "1"}], "letters": [{"title": "Brief", "id": "2"}]}})
    )
    school = integration.build_schools(home.service, home.store)[0]
    assert school["children"] == [{"key": home.key, "name": OWN_NAME, "class_name": "6B", "own_profile": True}]
    assert all(school["modules"][name] is True for name in ("letters", "absences", "timetable"))

    for unknown_lists in (True, False):
        state = integration.build_state(home.store, NoHolidays(), home.key, int(NOW_EPOCH), unknown_lists)
        for field in ("unread_letters", "unread_posts"):
            assert state[field] is None if unknown_lists else state[field]["count"] == 0
        assert state["open_absences"] == {"count": 0, "items": []}


def test_the_setup_offers_the_profile_and_keeps_its_mark_when_chosen(tmp_path):
    home = Home(tmp_path, OwnAccountSchool())
    home.store.update_connection(home.id, setup_complete=False)
    home.store.save_wizard({"step": "child", "connection_id": home.id, "school_url": "https://school.example"})
    client = home.api()
    offered = client.get(f"/api/children?connection={home.id}").json()
    assert ids(offered) == [OWN_ID]
    client.post("/api/wizard/child", json={"child_id": OWN_ID, "name": offered[0]["name"], "class_name": offered[0]["class_name"]})
    assert home.store.connection(home.id)["setup_complete"] is True
    assert home.stored == [{"child_id": OWN_ID, "own_profile": True, "name": OWN_NAME, "class_name": "6B"}]


def test_the_log_and_the_report_name_neither_person_nor_number(home, caplog):
    with caplog.at_level(logging.DEBUG):
        home.poll()
        home.school.plan_status = 500
        home.poll()
    lines = [record.getMessage() for record in caplog.records if record.name.startswith("app")]
    assert any("own profile" in line for line in lines)
    assert not [line for line in lines if "Noa" in line or "Beispiel" in line]
    report = diagnostics.build_report(home.service, log_lines=lines, versions={"app": "x", "home_assistant": "y"})
    assert "- Children: 0" in report
    assert "- Own profile of the account: yes" in report
    assert str(ACCOUNT_ID) not in report and "Noa" not in report


@pytest.mark.parametrize("payload", [None, [], {}, {"displayname": "Noa"}])
def test_an_answer_without_an_account_is_no_evidence(payload):
    assert parse_own_account(payload) is None


def test_the_name_falls_back_from_the_display_name_to_the_full_name():
    assert parse_own_account({"id": 1, "displayname": " Noa  B. ", "forename": "Noa"})["name"] == "Noa B."
    assert parse_own_account({"id": 1, "forename": "Noa", "surname": "Beispiel"})["name"] == "Noa Beispiel"


def test_a_short_number_in_a_conference_form_is_no_account_number(home, monkeypatch):
    home.poll()
    monkeypatch.setattr(home.connection._child_service, "names_own_profile", lambda value: str(value).strip() in ("12", home.key))
    sent = []
    monkeypatch.setattr(home.connection._conference_service, "submit", lambda *args: sent.append(args) or {"ok": True})
    assert home.connection.submit_conference_form("p", "f", "c", "s", {"slot": "12", "note": " 12 "})["ok"] is True
    with pytest.raises(DataError):
        home.connection.submit_conference_form("p", "f", "c", "s", {"child": home.key})
    assert len(sent) == 1
