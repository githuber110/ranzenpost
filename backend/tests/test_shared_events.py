from datetime import date

import pytest

from app import feed, integration, modules
from app.iserv.school_calendar import SchoolCalendarRead
from app.poller import Poller
from app.shared_events import SHARED_WITH, events_of_account, once_per_school
from app.store import Store
from tests.support import add_school
from tests.test_school_events import (
    EXAM,
    EXAMS,
    EXAM_FEED,
    FEED_ANSWERS,
    SCHOOL_CAL,
    SCHOOL_FEED,
    SOURCES_PATH,
    WINDOW,
    Answer,
    feed_service,
    titles,
)

PARENT, FIRST, SECOND = "parent", "first", "second"
EVERYONE = frozenset({PARENT, FIRST, SECOND})
HOST = "https://school.example"


class NoHolidays:
    def range_info(self, first, last, config, partial=False):
        return {"status": "ok", "days": {}}


def event(title, uid, source, shared=True, **values):
    return dict(
        {
            "uid": uid,
            "title": title,
            "start": "2026-10-20T18:00:00+02:00",
            "end": "2026-10-20T20:00:00+02:00",
            "all_day": False,
            "location": "",
            "calendar": "School",
            "category": "",
            "description": "",
            "invitation_open": False,
            "source": source,
            "shared": shared,
        },
        **values,
    )


CONCERT = event("Concert", "concert@school.example", "/school.all/calendar")
SPORTS = event("Sports day", "7", "/school.all/calendar")
EXAM_PLAN = event("Maths exam", "9", "exam", shared=False)


def three_accounts(tmp_path, listed, hosts=(HOST, HOST, HOST), offered=(True, True, True)):
    store = Store(tmp_path / "data")
    for connection_id, host, calendar in zip((PARENT, FIRST, SECOND), hosts, offered):
        add_school(store, host, connection_id=connection_id)
        store.connection_store(connection_id).save_modules({"modules": {modules.CALENDAR: calendar}})
    snapshot = store.load_calendar_snapshot()
    snapshot["schools"] = {
        connection_id: {"events": events, "last_success": 1, "sources": {}} for connection_id, events in listed.items()
    }
    store.save_calendar_snapshot(snapshot)
    return store


def names(store, connection_id, accounts=EVERYONE):
    return titles(events_of_account(store, store.load_calendar_snapshot(), connection_id, accounts))


def test_a_public_event_stays_with_the_first_account_and_exams_stay_with_each_child(tmp_path):
    store = three_accounts(
        tmp_path, {PARENT: [CONCERT, SPORTS], FIRST: [CONCERT, SPORTS, EXAM_PLAN], SECOND: [CONCERT, SPORTS, EXAM_PLAN]}
    )
    assert names(store, PARENT) == ["Concert", "Sports day"]
    assert names(store, FIRST) == ["Maths exam"]
    assert names(store, SECOND) == ["Maths exam"]
    kept = events_of_account(store, store.load_calendar_snapshot(), PARENT, EVERYONE)
    assert [item[SHARED_WITH] for item in kept] == [[FIRST, SECOND], [FIRST, SECOND]]


def test_an_event_the_first_account_does_not_hold_is_shown_by_the_next_one(tmp_path):
    store = three_accounts(tmp_path, {PARENT: [SPORTS], FIRST: [CONCERT, SPORTS], SECOND: [CONCERT]})
    assert names(store, PARENT) == ["Sports day"]
    assert names(store, FIRST) == ["Concert"]
    assert names(store, SECOND) == []


def test_an_account_without_the_calendar_takes_no_event_from_the_others(tmp_path):
    store = three_accounts(tmp_path, {PARENT: [CONCERT], FIRST: [CONCERT]}, offered=(False, True, True))
    assert names(store, FIRST) == ["Concert"]


def test_the_same_event_at_another_school_is_not_merged(tmp_path):
    store = three_accounts(tmp_path, {PARENT: [CONCERT], FIRST: [CONCERT]}, hosts=(HOST, "https://other.example", HOST))
    assert names(store, PARENT) == ["Concert"]
    assert names(store, FIRST) == ["Concert"]


@pytest.mark.parametrize(
    "changed",
    [
        {"title": "Concert moved"},
        {"start": "2026-10-21T18:00:00+02:00"},
        {"end": "2026-10-20T21:00:00+02:00"},
        {"all_day": True},
        {"invitation_open": True},
        {"shared": False},
        {"location": "Room 2"},
        {"description": "Bring a chair"},
    ],
)
def test_an_event_that_differs_is_never_hidden(changed):
    listed = once_per_school([(PARENT, "school.example", [CONCERT]), (FIRST, "school.example", [dict(CONCERT, **changed)])])
    assert [len(events) for events in listed.values()] == [1, 1]


def test_numbered_events_are_the_same_only_in_the_same_calendar():
    other = dict(SPORTS, source="/class.7b/home")
    listed = once_per_school([(PARENT, "school.example", [SPORTS]), (FIRST, "school.example", [other])])
    assert [len(events) for events in listed.values()] == [1, 1]


def test_events_stored_before_the_update_stay_until_the_next_poll():
    old = {key: value for key, value in CONCERT.items() if key != "shared"}
    listed = once_per_school([(PARENT, "school.example", [old]), (FIRST, "school.example", [old])])
    assert [len(events) for events in listed.values()] == [1, 1]


def test_the_stored_events_are_not_changed(tmp_path):
    store = three_accounts(tmp_path, {PARENT: [CONCERT], FIRST: [CONCERT]})
    names(store, PARENT)
    stored = store.load_calendar_snapshot()["schools"]
    assert SHARED_WITH not in stored[PARENT]["events"][0]
    assert titles(stored[FIRST]["events"]) == ["Concert"]


def test_home_assistant_gets_a_public_event_once_and_learns_who_shares_it(tmp_path):
    store = three_accounts(tmp_path, {PARENT: [CONCERT], FIRST: [CONCERT, EXAM_PLAN]})

    def answered(school, accounts=EVERYONE):
        return integration.build_events(
            store, NoHolidays(), "", integration.KIND_SCHOOL_EVENTS, *WINDOW, 1_791_000_000, school_id=school, accounts=accounts
        )

    assert [(item["summary"], item["shared_with"]) for item in answered(PARENT)] == [("Concert", [FIRST])]
    assert [(item["summary"], item["shared_with"]) for item in answered(FIRST)] == [("Maths exam", [])]
    for accounts in ((), frozenset({FIRST, SECOND})):
        assert [(item["summary"], item["shared_with"]) for item in answered(FIRST, accounts)] == [("Concert", []), ("Maths exam", [])]


def test_a_subscription_stands_alone_and_keeps_every_event(tmp_path):
    store = three_accounts(tmp_path, {PARENT: [CONCERT], FIRST: [CONCERT, EXAM_PLAN]})
    subscription = {"child_key": "", "school_id": FIRST, "components": ["school_events"], "label": "", "color": ""}
    events = feed.gather_events(subscription, store, NoHolidays(), open_without_region=True)
    assert sorted(item.summary for item in events) == ["Concert", "Maths exam"]


def test_shared_calendars_are_told_from_the_exam_plan_when_read(tmp_path):
    service, _ = feed_service(tmp_path)
    shared = {item["title"]: item["shared"] for item in service.read_school_calendar(*WINDOW).events}
    assert shared == {"Concert": True, "Dentist": True, "Class trip": True, "Maths exam": False}


def test_the_school_holidays_of_the_calendar_are_shared(tmp_path):
    holidays = {"id": "holiday", "label": "Holidays", "type": "plugin", "url": "/iserv/calendar/api/plugin?plugin=holiday"}
    exercise = {"id": "exercise", "label": "Tasks", "type": "plugin", "url": "/iserv/calendar/api/plugin?plugin=exercise"}
    service, _ = feed_service(
        tmp_path,
        {
            SOURCES_PATH: Answer(200, [holidays, exercise]),
            "/iserv/calendar/api/plugin?plugin=holiday": Answer(200, [dict(EXAM, title="Autumn break")]),
            "/iserv/calendar/api/plugin?plugin=exercise": Answer(200, [dict(EXAM, title="Essay")]),
        },
    )
    shared = {item["title"]: item["shared"] for item in service.read_school_calendar(*WINDOW).events}
    assert shared == {"Autumn break": True, "Essay": False}


def test_the_poll_keeps_the_mark_so_the_next_answer_merges(tmp_path):
    store = three_accounts(tmp_path, {})
    for connection_id in (PARENT, FIRST):
        (tmp_path / connection_id).mkdir()
        service, _ = feed_service(
            tmp_path / connection_id,
            {SOURCES_PATH: Answer(200, [SCHOOL_CAL, EXAMS]), SCHOOL_FEED: FEED_ANSWERS[SCHOOL_FEED], EXAM_FEED: Answer(200, [EXAM])},
        )
        poller = Poller(None, store=store)
        poller.clock = lambda: 1_791_000_000
        poller._today = lambda: date(2026, 10, 1)
        read = service.read_school_calendar(*WINDOW)
        reader = type("Reader", (), {"read_school_calendar": lambda self, first, last, read=read: SchoolCalendarRead(*read)})()
        poller._poll_school_calendar(reader, connection_id, True)
    assert names(store, PARENT) == ["Concert", "Dentist", "Maths exam"]
    assert names(store, FIRST) == ["Maths exam"]


def test_the_combined_feed_keeps_the_calendar_of_each_event(tmp_path):
    def read(name, own):
        (tmp_path / name).mkdir()
        payload = {own: [dict(EXAM, title="Dentist")], "/school.all/calendar": [dict(EXAM, title="Concert")], "exam": [EXAM]}
        answers = {SOURCES_PATH: Answer(404, None), "/iserv/calendar/feed/calendar-multi": Answer(200, payload)}
        service, client = feed_service(tmp_path / name, answers)
        fetch = client.fetch
        client.fetch = lambda path, params=None: answers.get(path) or fetch(path, params)
        return service.read_school_calendar(*WINDOW).events

    listed = once_per_school([(PARENT, "school.example", read("a", "/f.parent/home")), (FIRST, "school.example", read("b", "/m.child/home"))])
    assert sorted(titles(listed[PARENT])) == ["Concert", "Dentist", "Maths exam"]
    assert sorted(titles(listed[FIRST])) == ["Dentist", "Maths exam"]
