from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import aiohttp

from .const import CONFIRMED_ONLY_MODULES, MODULES, MOVE_DIRECTIONS, OWN_PROFILE_MODULES, REQUEST_TIMEOUT

ROUTE_INFO = "/api/integration/info"
ROUTE_STATE = "/api/integration/state"
ROUTE_EVENTS = "/api/integration/events"
ROUTE_SCHOOL = "/api/integration/school"
ROUTE_CHANGES = "/api/integration/changes"
ROUTE_FEED = "/api/integration/feed"
ROUTE_FEEDS = "/api/integration/feeds"
NOT_FOUND = 404
WEBHOOK_ID = re.compile(r"^ranzenpost_[0-9a-f]{32}$")
AUTH_STATUSES = (401, 403)
HEADER_INTEGRATION = "X-Ranzenpost-Integration"
HEADER_INSTALLED = "X-Ranzenpost-Integration-Installed"
KEY_SEPARATOR = ":"
OWN_CHILD_PREFIX = "own:"
KEY_SCHOOLS = "schools"
CHANGE_ID_SEPARATOR = "|"


class RanzenpostError(Exception):
    pass


class AuthError(RanzenpostError):
    pass


class ConnectionError(RanzenpostError):
    pass


class NotFoundError(ConnectionError):
    pass


def parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def school_of_key(key: str) -> str:
    school, separator, _ = str(key or "").partition(KEY_SEPARATOR)
    return school if separator else ""


def is_own_key(key: str) -> bool:
    return str(key or "").partition(KEY_SEPARATOR)[2].startswith(OWN_CHILD_PREFIX)


@dataclass(frozen=True)
class Child:
    key: str
    name: str
    class_name: str
    school_id: str
    own_profile: bool = False

    @property
    def first_name(self) -> str:
        parts = self.name.split()
        return parts[0] if parts else self.raw_id

    @property
    def raw_id(self) -> str:
        _, separator, rest = self.key.partition(KEY_SEPARATOR)
        return rest if separator else self.key

    @classmethod
    def from_json(cls, data: dict[str, Any], school_id: str = "") -> Child:
        key = str(data["key"])
        return cls(
            key=key,
            name=str(data.get("name") or ""),
            class_name=str(data.get("class_name") or ""),
            school_id=school_id or school_of_key(key),
            own_profile=data.get("own_profile") is True,
        )


@dataclass(frozen=True)
class Modules:
    available: frozenset[str]
    disabled: frozenset[str] = frozenset()

    @classmethod
    def from_json(cls, data: Any, disabled: Any = None) -> Modules:
        flags = data if isinstance(data, dict) else {}
        switched_off = disabled if isinstance(disabled, dict) else {}
        off = frozenset(name for name in MODULES if switched_off.get(name) is True)
        return cls(frozenset(name for name in MODULES if _offered(flags, name) and name not in off), off)

    def has(self, name: str) -> bool:
        return name in self.available

    def only(self, names: frozenset[str]) -> Modules:
        return Modules(self.available & names, self.disabled)

    def as_dict(self) -> dict[str, bool]:
        return {name: name in self.available for name in MODULES}


def _offered(flags: dict[str, Any], name: str) -> bool:
    if name in CONFIRMED_ONLY_MODULES:
        return flags.get(name) is True
    return flags.get(name, True) is not False


@dataclass(frozen=True)
class SchoolInfo:
    id: str
    name: str
    url_host: str
    modules: Modules
    status: str
    children: tuple[Child, ...]
    last_poll: datetime | None = None
    last_success: datetime | None = None
    status_reason: str = ""
    own_entries: bool = False
    mail: bool = False
    modules_known: bool = True

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> SchoolInfo:
        school_id = str(data.get("id") or "")
        return cls(
            id=school_id,
            name=str(data.get("name") or ""),
            url_host=str(data.get("url_host") or ""),
            modules=Modules.from_json(data.get("modules"), data.get("disabled")),
            status=str(data.get("status") or ""),
            children=tuple(Child.from_json(item, school_id) for item in data.get("children") or []),
            last_poll=parse_datetime(data.get("last_poll")),
            last_success=parse_datetime(data.get("last_success")),
            status_reason=str(data.get("status_reason") or ""),
            own_entries=data.get("own_entries") is True,
            mail=data.get("mail") is True,
            modules_known=data.get("modules_known") is not False,
        )

    @property
    def label(self) -> str:
        return self.name or self.url_host or self.id


@dataclass(frozen=True)
class OnlineFeed:
    id: str
    webhook_id: str
    cloud_url: str = ""
    external_url: str = ""
    reported: bool = False

    @classmethod
    def from_json(cls, data: Any) -> OnlineFeed | None:
        if not isinstance(data, dict):
            return None
        feed_id = str(data.get("id") or "")
        webhook_id = str(data.get("webhook_id") or "")
        if not feed_id or not WEBHOOK_ID.match(webhook_id):
            return None
        return cls(
            id=feed_id,
            webhook_id=webhook_id,
            cloud_url=str(data.get("cloud_url") or ""),
            external_url=str(data.get("external_url") or ""),
            reported=data.get("reported") is True,
        )


@dataclass(frozen=True)
class OutsideAccess:
    cloud: bool = False
    external: bool = False
    reported: bool = False

    @classmethod
    def from_json(cls, data: Any) -> OutsideAccess:
        if not isinstance(data, dict):
            return cls()
        return cls(
            cloud=data.get("cloud") is True,
            external=data.get("external") is True,
            reported=data.get("reported") is True,
        )


def _online_feeds(data: Any) -> tuple[OnlineFeed, ...]:
    if not isinstance(data, list):
        return ()
    feeds = (OnlineFeed.from_json(item) for item in data)
    return tuple(feed for feed in feeds if feed is not None)


@dataclass(frozen=True)
class Info:
    version: str
    schools: tuple[SchoolInfo, ...]
    language: str
    timezone: str
    feed_port_open: bool
    last_poll: datetime | None
    legacy: bool = False
    ingress_path: str = ""
    integration_version: str = ""
    online_feeds: tuple[OnlineFeed, ...] = ()
    outside_access: OutsideAccess = field(default_factory=OutsideAccess)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Info:
        return cls(
            version=str(data.get("version") or ""),
            schools=tuple(SchoolInfo.from_json(item) for item in data.get("schools") or []),
            language=str(data.get("language") or ""),
            timezone=str(data.get("timezone") or ""),
            feed_port_open=bool(data.get("feed_port_open")),
            last_poll=parse_datetime(data.get("last_poll")),
            legacy=KEY_SCHOOLS not in data,
            ingress_path=str(data.get("ingress_path") or ""),
            online_feeds=_online_feeds(data.get("online_feeds")),
            outside_access=OutsideAccess.from_json(data.get("outside_access")),
        )

    @property
    def children(self) -> tuple[Child, ...]:
        return tuple(child for school in self.schools for child in school.children)

    def school(self, school_id: str) -> SchoolInfo | None:
        return next((school for school in self.schools if school.id == school_id), None)

    def school_of(self, child: Child) -> SchoolInfo | None:
        return self.school(child.school_id)

    def modules_of(self, child: Child) -> Modules:
        school = self.school_of(child)
        modules = school.modules if school else Modules(frozenset(MODULES))
        return modules.only(OWN_PROFILE_MODULES) if child.own_profile else modules

    def own_profile_gone(self, key: str) -> bool:
        return is_own_key(key) and self.school(school_of_key(key)) is not None and all(child.key != key for child in self.children)

    @property
    def many_schools(self) -> bool:
        return len(self.schools) > 1


def _text_map(data: Any) -> dict[str, str]:
    return {str(key): str(value or "") for key, value in data.items()} if isinstance(data, dict) else {}


def _move_direction(value: Any) -> str:
    return value if value in MOVE_DIRECTIONS else ""


def _isoformat(value: date | datetime | None) -> str | None:
    return value.isoformat() if value else None


@dataclass(frozen=True)
class Lesson:
    subject: str
    subject_code: str
    teacher: str
    room: str
    start: datetime
    end: datetime
    substitution: bool
    cancelled: bool
    note: str
    date: date | None = None
    weekday: str = ""
    period: int = 0
    kind: str = ""
    before: dict[str, str] = field(default_factory=dict)
    after: dict[str, str] = field(default_factory=dict)
    minutes_until: int = 0
    minutes_left: int = 0
    moved: str = ""

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Lesson:
        return cls(
            subject=str(data.get("subject") or ""),
            subject_code=str(data.get("subject_code") or ""),
            teacher=str(data.get("teacher") or ""),
            room=str(data.get("room") or ""),
            start=parse_datetime(data["start"]),
            end=parse_datetime(data["end"]),
            substitution=bool(data.get("substitution")),
            cancelled=bool(data.get("cancelled")),
            note=str(data.get("note") or ""),
            date=parse_date(data.get("date")),
            weekday=str(data.get("weekday") or ""),
            period=int(data.get("period") or 0),
            kind=str(data.get("kind") or ""),
            before=_text_map(data.get("before")),
            after=_text_map(data.get("after")),
            minutes_until=int(data.get("minutes_until") or 0),
            minutes_left=int(data.get("minutes_left") or 0),
            moved=_move_direction(data.get("moved")),
        )

    def as_attributes(self) -> dict[str, Any]:
        return {
            "date": _isoformat(self.date),
            "weekday": self.weekday,
            "period": self.period,
            "subject": self.subject,
            "subject_code": self.subject_code,
            "teacher": self.teacher,
            "room": self.room,
            "start": _isoformat(self.start),
            "end": _isoformat(self.end),
            "substitution": self.substitution,
            "cancelled": self.cancelled,
            "kind": self.kind,
            "moved": self.moved,
            "before": dict(self.before),
            "after": dict(self.after),
            "note": self.note,
            "minutes_until": self.minutes_until,
            "minutes_left": self.minutes_left,
        }


@dataclass(frozen=True)
class Notice:
    title: str
    sender: str
    date: date | None
    child: str
    id: str = ""
    text: str = ""
    seen: int = 0

    @classmethod
    def from_json(cls, data: Any) -> Notice:
        if not isinstance(data, dict):
            return cls(title=str(data or ""), sender="", date=None, child="")
        seen = data.get("seen")
        return cls(
            title=str(data.get("title") or ""),
            sender=str(data.get("sender") or ""),
            date=parse_date(data.get("date")),
            child=str(data.get("child") or ""),
            id=str(data.get("id") or ""),
            text=str(data.get("text") or ""),
            seen=seen if isinstance(seen, int) and not isinstance(seen, bool) and seen > 0 else 0,
        )

    def as_attributes(self) -> dict[str, Any]:
        attributes = {"title": self.title, "sender": self.sender, "date": _isoformat(self.date), "child": self.child}
        for name in ("id", "text"):
            if getattr(self, name):
                attributes[name] = getattr(self, name)
        return attributes


@dataclass(frozen=True)
class Notices:
    count: int
    items: tuple[Notice, ...]
    fresh: tuple[Notice, ...] | None = None
    ids: tuple[str, ...] | None = None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Notices:
        fresh = data.get("fresh")
        ids = data.get("ids")
        return cls(
            count=int(data.get("count") or 0),
            items=tuple(Notice.from_json(item) for item in data.get("items") or []),
            fresh=tuple(Notice.from_json(item) for item in fresh) if isinstance(fresh, list) else None,
            ids=tuple(str(item) for item in ids if item) if isinstance(ids, list) else None,
        )

    def as_attributes(self) -> list[dict[str, Any]]:
        return [item.as_attributes() for item in self.items]


@dataclass(frozen=True)
class SchoolDay:
    date: date | None
    weekday: str
    days_until: int
    start: datetime | None
    end: datetime | None
    lessons: int
    first_lesson: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> SchoolDay:
        return cls(
            date=parse_date(data.get("date")),
            weekday=str(data.get("weekday") or ""),
            days_until=int(data.get("days_until") or 0),
            start=parse_datetime(data.get("start")),
            end=parse_datetime(data.get("end")),
            lessons=int(data.get("lessons") or 0),
            first_lesson=str(data.get("first_lesson") or ""),
        )

    def as_attributes(self) -> dict[str, Any]:
        return {
            "date": _isoformat(self.date),
            "weekday": self.weekday,
            "days_until": self.days_until,
            "end": _isoformat(self.end),
            "lessons": self.lessons,
            "first_lesson": self.first_lesson,
        }


@dataclass(frozen=True)
class Exam:
    date: date | None
    weekday: str
    days_until: int
    period: int
    subject: str
    subject_code: str
    name: str
    start: datetime | None
    end: datetime | None
    teacher: str
    room: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Exam:
        return cls(
            date=parse_date(data.get("date")),
            weekday=str(data.get("weekday") or ""),
            days_until=int(data.get("days_until") or 0),
            period=int(data.get("period") or 0),
            subject=str(data.get("subject") or ""),
            subject_code=str(data.get("subject_code") or ""),
            name=str(data.get("name") or ""),
            start=parse_datetime(data.get("start")),
            end=parse_datetime(data.get("end")),
            teacher=str(data.get("teacher") or ""),
            room=str(data.get("room") or ""),
        )

    def as_attributes(self) -> dict[str, Any]:
        return {
            "date": _isoformat(self.date),
            "weekday": self.weekday,
            "days_until": self.days_until,
            "period": self.period,
            "subject": self.subject,
            "subject_code": self.subject_code,
            "name": self.name,
            "start": _isoformat(self.start),
            "end": _isoformat(self.end),
            "teacher": self.teacher,
            "room": self.room,
        }


@dataclass(frozen=True)
class Absence:
    kind: str
    summary: str
    start: date | None
    end: date | None
    status: str
    days_until: int

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Absence:
        return cls(
            kind=str(data.get("kind") or ""),
            summary=str(data.get("summary") or ""),
            start=parse_date(data.get("start")),
            end=parse_date(data.get("end")),
            status=str(data.get("status") or ""),
            days_until=int(data.get("days_until") or 0),
        )

    def as_attributes(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "summary": self.summary,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "status": self.status,
            "days_until": self.days_until,
        }


@dataclass(frozen=True)
class State:
    now_lesson: Lesson | None
    next_lesson: Lesson | None
    school_end_today: datetime | None
    next_school_day: SchoolDay | None
    changes_today: tuple[Lesson, ...]
    unread_letters: Notices | None
    unread_posts: Notices | None
    open_absences: tuple[Absence, ...]
    next_absence: Absence | None
    next_exam: Exam | None
    exams_upcoming: tuple[Exam, ...]
    exam_days: int
    school_day_today: bool
    timetable_changed_today: bool
    timetable_last_updated: datetime | None
    timetable_last_updated_source: str
    unknown: frozenset[str] = frozenset()
    lessons_ahead: tuple[Lesson, ...] | None = None

    def knows(self, name: str | None) -> bool:
        return name is None or name not in self.unknown

    def _timed_lessons(self) -> tuple[Lesson, ...]:
        if self.lessons_ahead is not None:
            listed = self.lessons_ahead
        else:
            listed = tuple(lesson for lesson in (self.now_lesson, self.next_lesson) if lesson is not None)
        return tuple(lesson for lesson in listed if lesson.start is not None and lesson.end is not None)

    def lesson_at(self, now: datetime) -> Lesson | None:
        return next((lesson for lesson in self._timed_lessons() if lesson.start <= now < lesson.end), None)

    def lesson_after(self, now: datetime) -> Lesson | None:
        found = next((lesson for lesson in self._timed_lessons() if lesson.start > now), None)
        if found is None and self.lessons_ahead is None:
            return self.next_lesson
        return found

    def next_boundary(self, now: datetime) -> datetime | None:
        moments = [moment for lesson in self._timed_lessons() for moment in (lesson.start, lesson.end) if moment > now]
        return min(moments, default=None)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> State:
        absences = data.get("open_absences") or {}
        exams = data.get("exams_upcoming") or {}
        return cls(
            now_lesson=Lesson.from_json(data["now_lesson"]) if data.get("now_lesson") else None,
            next_lesson=Lesson.from_json(data["next_lesson"]) if data.get("next_lesson") else None,
            school_end_today=parse_datetime(data.get("school_end_today")),
            next_school_day=SchoolDay.from_json(data["next_school_day"]) if data.get("next_school_day") else None,
            changes_today=tuple(Lesson.from_json(item) for item in data.get("changes_today") or []),
            unread_letters=_notices_or_none(data.get("unread_letters")),
            unread_posts=_notices_or_none(data.get("unread_posts")),
            open_absences=tuple(Absence.from_json(item) for item in absences.get("items") or []),
            next_absence=Absence.from_json(data["next_absence"]) if data.get("next_absence") else None,
            next_exam=Exam.from_json(data["next_exam"]) if data.get("next_exam") else None,
            exams_upcoming=tuple(Exam.from_json(item) for item in exams.get("items") or []),
            exam_days=int(exams.get("days") or 0),
            school_day_today=bool(data.get("school_day_today")),
            timetable_changed_today=bool(data.get("timetable_changed_today")),
            timetable_last_updated=parse_datetime(data.get("timetable_last_updated")),
            timetable_last_updated_source=str(data.get("timetable_last_updated_source") or ""),
            unknown=frozenset(str(item) for item in data.get("unknown") or [] if isinstance(item, str)),
            lessons_ahead=(
                tuple(Lesson.from_json(item) for item in data["lessons_ahead"])
                if isinstance(data.get("lessons_ahead"), list)
                else None
            ),
        )


@dataclass(frozen=True)
class Event:
    uid: str
    summary: str
    description: str
    location: str
    start: date | datetime
    end: date | datetime
    all_day: bool
    cancelled: bool
    color: str
    subject_code: str = ""
    subject: str = ""
    name: str = ""
    kind: str = ""
    teacher: str = ""
    substitution: bool | None = None
    moved: str = ""
    shared_with: tuple[str, ...] = ()

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Event:
        all_day = bool(data.get("all_day"))
        parser = parse_date if all_day else parse_datetime
        return cls(
            uid=str(data["uid"]),
            summary=str(data.get("summary") or ""),
            description=str(data.get("description") or ""),
            location=str(data.get("location") or ""),
            start=parser(data["start"]),
            end=parser(data["end"]),
            all_day=all_day,
            cancelled=bool(data.get("cancelled")),
            color=str(data.get("color") or ""),
            subject_code=str(data.get("subject_code") or ""),
            subject=str(data.get("subject") or ""),
            name=str(data.get("name") or ""),
            kind=str(data.get("kind") or ""),
            teacher=str(data.get("teacher") or ""),
            substitution=bool(data["substitution"]) if "substitution" in data else None,
            moved=_move_direction(data.get("moved")),
            shared_with=tuple(str(school) for school in data.get("shared_with") or ()),
        )


@dataclass(frozen=True)
class Holiday:
    name: str
    start: date
    end: date
    days_until: int = 0


@dataclass(frozen=True)
class Conference:
    date: date
    title: str
    details: tuple[str, ...] = ()
    days_until: int = 0


def _holiday(data: Any) -> Holiday | None:
    if not data:
        return None
    return Holiday(
        name=str(data.get("name") or ""),
        start=parse_date(data["start"]),
        end=parse_date(data["end"]),
        days_until=int(data.get("days_until") or 0),
    )


def _notices_or_none(data: Any) -> Notices | None:
    return Notices.from_json(data) if isinstance(data, dict) else None


@dataclass(frozen=True)
class School:
    next_holiday: Holiday | None
    next_conference: Conference | None
    region: str
    next_free_day: Holiday | None = None
    unread_letters: Notices | None = None
    unread_posts: Notices | None = None
    unread_mail: int | None = None
    open_tasks: Notices | None = None
    news: Notices | None = None
    unread_forum_posts: Notices | None = None
    texts: Notices | None = None
    open_todos: Notices | None = None
    print_jobs: Notices | None = None
    course_selections: Notices | None = None
    video_rooms: Notices | None = None
    polls: Notices | None = None
    unknown: frozenset[str] = frozenset()

    def knows(self, name: str | None) -> bool:
        return name is None or name not in self.unknown

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> School:
        conference = data.get("next_conference")
        return cls(
            next_holiday=_holiday(data.get("next_holiday")),
            next_free_day=_holiday(data.get("next_free_day")),
            next_conference=(
                Conference(
                    date=parse_date(conference["date"]),
                    title=str(conference.get("title") or ""),
                    details=tuple(str(item) for item in conference.get("details") or []),
                    days_until=int(conference.get("days_until") or 0),
                )
                if conference
                else None
            ),
            region=str(data.get("region") or ""),
            unread_letters=_notices_or_none(data.get("unread_letters")),
            unread_posts=_notices_or_none(data.get("unread_posts")),
            unread_mail=_count_or_none(data.get("unread_mail")),
            open_tasks=_notices_or_none(data.get("open_tasks")),
            news=_notices_or_none(data.get("news")),
            unread_forum_posts=_notices_or_none(data.get("unread_forum_posts")),
            texts=_notices_or_none(data.get("texts")),
            open_todos=_notices_or_none(data.get("open_todos")),
            print_jobs=_notices_or_none(data.get("print_jobs")),
            course_selections=_notices_or_none(data.get("course_selections")),
            video_rooms=_notices_or_none(data.get("video_rooms")),
            polls=_notices_or_none(data.get("polls")),
            unknown=frozenset(str(item) for item in data.get("unknown") or [] if isinstance(item, str)),
        )


def _count_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


@dataclass(frozen=True)
class Change:
    child_key: str
    school_id: str
    at: datetime | None
    kind: str
    summary: str
    date: date | None
    period: int
    new: bool

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Change:
        child_key = str(data.get("child_key") or "")
        return cls(
            child_key=child_key,
            school_id=str(data.get("school_id") or school_of_key(child_key)),
            at=parse_datetime(data.get("at")),
            kind=str(data.get("kind") or ""),
            summary=str(data.get("summary") or ""),
            date=parse_date(data.get("date")),
            period=int(data.get("period") or 0),
            new=bool(data.get("new")),
        )

    @property
    def key(self) -> tuple[str, str, str, str, str, int]:
        return (
            self.child_key,
            self.at.isoformat() if self.at else "",
            self.kind,
            self.summary,
            self.date.isoformat() if self.date else "",
            self.period,
        )

    @property
    def id(self) -> str:
        return CHANGE_ID_SEPARATOR.join(str(part) for part in self.key)


@dataclass
class RanzenpostApi:
    session: aiohttp.ClientSession
    host: str
    port: int
    token: str
    timeout: float = REQUEST_TIMEOUT
    integration_version: str = ""
    installed_version: str = ""
    base_url: str = field(init=False)

    def __post_init__(self) -> None:
        self.base_url = f"http://{self.host}:{int(self.port)}"

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}"}
        if self.integration_version:
            headers[HEADER_INTEGRATION] = self.integration_version
        if self.installed_version:
            headers[HEADER_INSTALLED] = self.installed_version
        return headers

    async def _get(self, route: str, params: dict[str, str] | None = None) -> Any:
        return await self._request("GET", route, params=params)

    async def _post(self, route: str, body: Any) -> Any:
        return await self._request("POST", route, body=body)

    async def _request(
        self, method: str, route: str, params: dict[str, str] | None = None, body: Any = None
    ) -> Any:
        try:
            async with (
                asyncio.timeout(self.timeout),
                self.session.request(
                    method, self.base_url + route, params=params, json=body, headers=self._headers()
                ) as response,
            ):
                if response.status in AUTH_STATUSES:
                    raise AuthError(f"{route} answered {response.status}")
                if response.status == NOT_FOUND:
                    raise NotFoundError(f"{route} answered {response.status}")
                if response.status != 200:
                    raise ConnectionError(f"{route} answered {response.status}")
                return await response.json()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as err:
            raise ConnectionError(f"{route} could not be read: {err}") from err

    async def info(self) -> Info:
        return Info.from_json(await self._get(ROUTE_INFO))

    async def state(self, child_key: str) -> State:
        return State.from_json(await self._get(ROUTE_STATE, {"child": child_key}))

    async def events(
        self, child_key: str, kind: str, start: date, end: date, school_id: str = "", purpose: str = "", accounts: str = ""
    ) -> list[Event]:
        params = {"child": child_key, "kind": kind, "start": start.isoformat(), "end": end.isoformat()}
        if school_id:
            params["school"] = school_id
        if purpose:
            params["purpose"] = purpose
        if accounts:
            params["accounts"] = accounts
        return [Event.from_json(item) for item in await self._get(ROUTE_EVENTS, params)]

    async def school(self, school_id: str) -> School:
        return School.from_json(await self._get(ROUTE_SCHOOL, {"id": school_id}))

    async def changes(self) -> list[Change]:
        return [Change.from_json(item) for item in await self._get(ROUTE_CHANGES)]

    async def feed(self, feed_id: str, webhook_id: str) -> str:
        data = await self._get(ROUTE_FEED, {"id": feed_id, "webhook": webhook_id})
        calendar = data.get("calendar") if isinstance(data, dict) else None
        if not isinstance(calendar, str):
            raise ConnectionError(f"{ROUTE_FEED} answered no calendar")
        return calendar

    async def report_feeds(self, feeds: list[dict[str, str]], outside: dict[str, bool] | None = None) -> None:
        body: dict[str, Any] = {"feeds": feeds}
        if outside is not None:
            body["outside"] = outside
        await self._post(ROUTE_FEEDS, body)
