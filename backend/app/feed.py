import hashlib
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from . import berlin, cancellations, feed_ics, holidays, marks, messages, own_entries, period_grid
from .mapping import configured_time, subject_base
from .shared_events import SHARED_WITH, events_of_account
from .store import config_for_connection, connection_display_name, owning_connection, split_child_key
from .subscriptions import (
    COMPONENT_ABSENCES,
    COMPONENT_MARKS,
    COMPONENT_OWN_ENTRIES,
    COMPONENT_PUBLIC_HOLIDAYS,
    COMPONENT_SCHOOL_EVENTS,
    COMPONENT_SCHOOL_HOLIDAYS,
    COMPONENT_TIMETABLE,
    child_first_name,
    child_name,
    allowed_components,
    label_carries_child_name,
)

LESSON_MINUTES = 45
WEEKS_BACK = 2
WEEKS_AHEAD = 3
HOLIDAY_DAYS_AHEAD = 365
MARK_DAYS_BACK = 30
STALE_AFTER_SECONDS = 24 * 60 * 60
STATE_RETENTION_SECONDS = 30 * 24 * 60 * 60
STATE_TOUCH_SECONDS = 60 * 60
TAG_LENGTH = 16
UID_DOMAIN = "ranzenpost.local"
SCHOOL_EVENT_KIND = "school_event"
NOTICE_KIND = "notice"
DEFAULT_CALENDAR_COLOR = "#0e6b70"
WEEK_SPAN_DAYS = 6

CHANGE_PREFIX_KEYS = {
    "cancelled": "timetable.change.cancelled",
    "changed": "timetable.change.changed",
    "added": "timetable.change.added",
}
CHANGE_STATUS_KEYS = {
    "cancelled": "timetable.banner.cancelled",
    "changed": "timetable.banner.changed",
    "added": "timetable.banner.added",
}
FIELD_LABEL_KEYS = {
    "subject": "timetable.field.subject",
    "teacher": "timetable.field.teacher",
    "room": "timetable.field.room",
    "class": "timetable.field.class",
}
FIELD_VALUE_SOURCES = {
    "subject": ("subject_label", "subject_code"),
    "teacher": ("teacher_surname", "teacher_label", "teacher_code"),
    "room": ("room",),
    "class": ("classes",),
}
PREVIOUS_VALUE_SOURCES = {
    "subject": ("subject",),
    "teacher": ("teacher_surname", "teacher"),
    "room": ("room",),
    "class": ("class",),
}
SCHOOL_CHANGE_KEY = "timetable.change.school"
SCHOOL_STATUS_KEY = "timetable.banner.school"
MOVE_SUMMARY_KEYS = {"moved_to": "calendar.event.summary.movedTo", "moved_from": "calendar.event.summary.movedFrom"}
MOVE_DETAIL_KEYS = {"moved_to": "calendar.detail.movedTo", "moved_from": "calendar.detail.movedFrom"}
PLACELESS_SUMMARY_KEYS = {"moved_to": "calendar.event.summary.movedAway", "moved_from": "calendar.event.summary.movedHere"}
PLACELESS_DETAIL_KEYS = {"moved_to": "calendar.detail.movedAway", "moved_from": "calendar.detail.movedHere"}
HIDDEN_TEACHER_KEY = "timetable.teacher.hidden"
HOLIDAY_FALLBACK_KEYS = {
    holidays.KIND_SCHOOL: "holidays.day.free",
    holidays.KIND_PUBLIC: "holidays.day.public",
}
MARK_SUMMARY_KEY = "calendar.mark.summary"
MARK_SUMMARY_NAMED_KEY = "calendar.mark.summary.named"
MARK_NOTICE_KEY = "calendar.mark.notice"
OWN_DROP_NOTICE_KEY = "calendar.cancellation.notice"
MARK_FALLBACK_PREFIX = "!"
DROPPED_SUMMARY_KEY = "calendar.event.summary.cancelled"
EXAM_SUMMARY_KEY = "calendar.event.summary.exam"
CALENDAR_NAME_KEY = "calendar.name"
EXAM_SUMMARY_NAMED_KEY = "calendar.event.summary.exam.named"
EXAM_DETAIL_KEY = "calendar.detail.exam"
EXAM_DETAIL_PLAIN_KEY = "calendar.detail.exam.plain"
ABSENCE_STATUS_KEYS = {
    "accepted": "absence.status.accepted",
    "open": "absence.status.open",
    "rejected": "absence.status.rejected",
}
ABSENCE_FEED_STATUSES = ("accepted", "")
ABSENCE_KIND_SICK = "sick"

_STATE_LOCK = threading.Lock()


@dataclass(frozen=True)
class FeedEvent:
    uid: str
    summary: str
    description: str
    location: str
    start: object
    end: object
    all_day: bool
    transparent: bool
    color: str = ""
    category: str = ""
    cancelled: bool = False
    subject_code: str = ""
    subject: str = ""
    name: str = ""
    kind: str = ""
    teacher: str = ""
    substitution: bool = False
    moved: str = ""
    shared_with: tuple = ()


def _short_tag(seed):
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:TAG_LENGTH]


def child_tag(child_key):
    return _short_tag(split_child_key(child_key)[1] or str(child_key or ""))


def subscription_tag(subscription):
    child_id = subscription.get("child_key", "")
    stored = str(subscription.get("id") or "")
    if child_id or not stored:
        return child_tag(child_id)
    return _short_tag("subscription:" + stored)


def lesson_window(today):
    monday = today - timedelta(days=today.weekday())
    start = monday - timedelta(days=7 * WEEKS_BACK)
    end = monday + timedelta(days=7 * (WEEKS_AHEAD + 1) - 1)
    return start, end


def _text(language, key, variables=None):
    return messages.text_in(language, key, variables)


def _translated(language, key, variables=None):
    if not key:
        return ""
    rendered = messages.text_in(language, key, variables)
    return "" if rendered == key else rendered


def _optional_text(language, key):
    return _translated(language, key)


def _date(language, value):
    return messages.date_in(language, value)


def _detail_line(language, label_key, value):
    return _text(language, "calendar.detail.line", {"label": _text(language, label_key), "value": value})


def _lesson_time_range(start_time, minutes=LESSON_MINUTES):
    hour, minute = (int(part) for part in str(start_time).split(":"))
    start = timedelta(hours=hour, minutes=minute)
    end = start + timedelta(minutes=minutes)
    return _clock(start), _clock(end)


def _clock(span):
    total = int(span.total_seconds() // 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def lesson_block(payload, open_without_region=False):
    if payload.get("status") == holidays.STATUS_PARTIAL:
        return lambda day: holidays.day_unknown(payload, day, open_without_region)
    return holidays.day_unknown(payload, None, open_without_region)


def blocked_on(blocked, day):
    return blocked(day) if callable(blocked) else bool(blocked)


def blocked_span(blocked, start, end):
    days = [day for day in _days_between(start, end) if blocked_on(blocked, day)]
    return (days[0], days[-1]) if days else None


def clock_text(value):
    minutes = period_grid.loose_minutes_of(value)
    return period_grid.clock_of(minutes) if minutes is not None else ""


def lesson_start(day, start_time):
    hour, minute = (int(part) for part in str(start_time).split(":"))
    return datetime(day.year, day.month, day.day, hour, minute)


def _first_value(source, keys):
    for key in keys:
        value = source.get(key)
        if value:
            return value
    return ""


def field_value(lesson, name):
    return _first_value(lesson, FIELD_VALUE_SOURCES[name])


def previous_value(previous, name):
    return _first_value(previous, PREVIOUS_VALUE_SOURCES[name])


def subject_of(language, lesson):
    return (
        lesson.get("subject_label")
        or lesson.get("subject_code")
        or _text(language, "timetable.lesson.fallback")
    )


def bare_change(lesson):
    return lesson.get("change_kind") == "changed" and bool(lesson.get("no_details"))


def _status_key(lesson):
    return SCHOOL_STATUS_KEY if bare_change(lesson) else CHANGE_STATUS_KEYS.get(lesson.get("change_kind") or "")


def _move(lesson, name):
    value = lesson.get(name)
    return value if isinstance(value, dict) else None


def _placed(moved):
    return bool(moved.get("date") and moved.get("period"))


def move_direction(lesson):
    if lesson.get("change_kind") == "cancelled":
        return "away" if _move(lesson, "moved_to") is not None else ""
    if lesson.get("change_kind"):
        return "here" if _move(lesson, "moved_from") is not None else ""
    return ""


def move_target(language, moved, origin=False):
    day = holidays.parse_day(moved.get("date"))
    shown = messages.date_in(language, day, short=True) if day else str(moved.get("date") or "")
    period = moved.get("period")
    end = moved.get("period_end") or period
    base = "calendar.move.fromTarget" if origin else "calendar.move.target"
    key = base if end == period else base + "Range"
    return _text(language, key, {"date": shown, "period": period, "end": end})


def _moved_summary(language, lesson, name, title):
    moved = _move(lesson, name)
    if moved is None:
        return None
    if not _placed(moved):
        return _text(language, PLACELESS_SUMMARY_KEYS[name], {"title": title})
    return _text(language, MOVE_SUMMARY_KEYS[name], {"target": move_target(language, moved, name == "moved_from"), "title": title})


def lesson_summary(language, lesson, exam=None):
    subject = subject_of(language, lesson)
    teacher = field_value(lesson, "teacher")
    key = "calendar.event.summary" if teacher else "calendar.event.summary.noTeacher"
    title = _text(
        language,
        key,
        {"period": lesson.get("period", ""), "subject": subject, "teacher": teacher},
    )
    if lesson.get("change_kind") == "cancelled":
        return _moved_summary(language, lesson, "moved_to", title) or _text(language, DROPPED_SUMMARY_KEY, {"title": title})
    if exam is not None:
        name = str(exam.get("name") or "")
        key = EXAM_SUMMARY_NAMED_KEY if name else EXAM_SUMMARY_KEY
        return _text(language, key, {"title": title, "name": name})
    moved = _moved_summary(language, lesson, "moved_from", title)
    if moved:
        return moved
    prefix_key = SCHOOL_CHANGE_KEY if bare_change(lesson) else CHANGE_PREFIX_KEYS.get(lesson.get("change_kind") or "")
    if not prefix_key:
        return title
    return _text(
        language,
        "calendar.event.summary.prefixed",
        {"prefix": _text(language, prefix_key), "title": title},
    )


def lesson_description(language, lesson, day, parallel_count, start_time=None, exam=None, minutes=LESSON_MINUTES):
    none_text = _text(language, "common.none")
    rows = [_detail_line(language, "calendar.detail.date", _date(language, day))]
    if start_time is None:
        start_time = lesson.get("start_time")
    if start_time:
        opening, closing = _lesson_time_range(start_time, minutes)
        rows.append(
            _detail_line(
                language,
                "calendar.detail.time",
                _text(language, "calendar.detail.timeRange", {"start": opening, "end": closing}),
            )
        )
    rows.append(
        _detail_line(
            language,
            "timetable.fact.period",
            _text(language, "timetable.fact.periodValue", {"period": lesson.get("period", "")}),
        )
    )
    rows.append(_detail_line(language, "timetable.field.subject", subject_of(language, lesson)))
    rows.append(
        _detail_line(language, "timetable.field.teacher", field_value(lesson, "teacher") or none_text)
    )
    rows.append(_detail_line(language, "timetable.field.room", field_value(lesson, "room") or none_text))
    if lesson.get("is_class_teacher"):
        rows.append(
            _detail_line(language, "timetable.fact.role", _text(language, "timetable.fact.classTeacher"))
        )
    status_key = _status_key(lesson)
    if status_key:
        rows.append(_detail_line(language, "calendar.detail.status", _text(language, status_key)))
    rows.extend(_change_rows(language, lesson, none_text))
    if exam is not None:
        name = str(exam.get("name") or "")
        rows.append(
            _text(language, EXAM_DETAIL_KEY, {"name": name})
            if name
            else _text(language, EXAM_DETAIL_PLAIN_KEY)
        )
        notice = _translated(language, MARK_NOTICE_KEY)
        if notice:
            rows.append(notice)
    if parallel_count > 1:
        rows.append(
            _text(language, "calendar.detail.parallel", {"count": parallel_count})
        )
    return "\n".join(rows)


def _change_rows(language, lesson, none_text):
    lines = _change_lines(language, lesson, none_text)
    if not lines:
        return []
    return [_text(language, "timetable.changes.title")] + lines


def change_note(language, lesson):
    return "\n".join(_change_lines(language, lesson, _text(language, "common.none")))


def _after_value(language, lesson, name, none_text):
    value = field_value(lesson, name)
    if value:
        return value
    if name == "teacher" and lesson.get("teacher_hidden"):
        return _text(language, HIDDEN_TEACHER_KEY)
    return none_text


def _change_lines(language, lesson, none_text):
    previous = lesson.get("previous") or {}
    fields = [name for name in (lesson.get("changed_fields") or []) if name in FIELD_LABEL_KEYS]
    rows = []
    for name in fields:
        rows.append(
            _text(
                language,
                "calendar.detail.changeLine",
                {
                    "field": _text(language, FIELD_LABEL_KEYS[name]),
                    "before": previous_value(previous, name) or none_text,
                    "after": _after_value(language, lesson, name, none_text),
                },
            )
        )
    for name, key in MOVE_DETAIL_KEYS.items():
        moved = _move(lesson, name)
        if moved is not None and _placed(moved):
            rows.append(_text(language, key, {"target": move_target(language, moved, name == "moved_from")}))
        elif moved is not None:
            rows.append(_text(language, PLACELESS_DETAIL_KEYS[name], {}))
    note = str(lesson.get("change_note") or "").strip()
    if note:
        rows.append(_text(language, "calendar.detail.note", {"note": note}))
    return rows


def _lesson_identity(lesson):
    return (
        str(lesson.get("date") or ""),
        int(lesson.get("period") or 0),
        str(lesson.get("subject_code") or ""),
        str(lesson.get("teacher_code") or ""),
        str(lesson.get("room") or ""),
        str(lesson.get("change_kind") or ""),
    )


def _subject_entry(config, lesson):
    subjects = (config or {}).get("subjects") or {}
    key = str(lesson.get("subject_key") or "")
    entry = subjects.get(key) if key else None
    if isinstance(entry, dict):
        return key, entry
    code = str(lesson.get("subject_code") or "")
    for name, candidate in subjects.items():
        if isinstance(candidate, dict) and (candidate.get("code") or name) == code:
            return name, candidate
    entry = subjects.get(code)
    if isinstance(entry, dict):
        return code, entry
    return "", None


def relabel(config, lesson):
    key, subject = _subject_entry(config, lesson)
    teacher = ((config or {}).get("teachers") or {}).get(str(lesson.get("teacher_code") or ""))
    shown = dict(lesson)
    if subject is not None:
        shown["subject_code"] = subject.get("code") or key
        shown["subject_label"] = subject.get("label") or shown.get("subject_label") or key
        shown["color"] = subject.get("color") or shown.get("color") or ""
    if isinstance(teacher, dict):
        shown["teacher_label"] = teacher.get("label") or shown.get("teacher_label") or ""
        shown["teacher_surname"] = teacher.get("surname") or shown.get("teacher_surname") or ""
    return shown


def lessons_in_window(snapshot, child_id, start, end, config=None):
    child = (snapshot.get("children") or {}).get(child_id) or {}
    weeks = child.get("weeks") or {}
    collected = {}
    for week in weeks.values():
        if not isinstance(week, dict):
            continue
        for lesson in week.get("lessons") or []:
            day = holidays.parse_day(lesson.get("date"))
            if day is None or day < start or day > end:
                continue
            shown = relabel(config, lesson) if config is not None else lesson
            collected[_lesson_identity(shown)] = (day, shown)
    return collected


def _grouped_lessons(collected):
    grouped = {}
    for identity, (day, lesson) in collected.items():
        grouped.setdefault((day, int(lesson.get("period") or 0)), []).append((identity, lesson))
    for slot in grouped.values():
        slot.sort(key=lambda item: item[0][2:])
    return grouped


def subject_color(config, lesson):
    entry = _subject_entry(config, lesson)[1]
    configured = entry.get("color") if isinstance(entry, dict) else ""
    return subject_base(configured or lesson.get("color") or "")


def subject_category(language, lesson):
    return subject_of(language, lesson)


def dropped_slots(entries, child_key):
    slots = set()
    for entry in entries or []:
        if child_key and entry.get("child_key") != child_key:
            continue
        day = holidays.parse_day(entry.get("date"))
        if day is None:
            continue
        slots.add((day, int(entry.get("period") or 0), marks.plain_code(entry.get("subject_code"))))
    return slots


def lesson_dropped(dropped, day, lesson):
    period = int(lesson.get("period") or 0)
    if (day, period, "") in dropped:
        return True
    return any(slot_day == day and slot_period == period and marks.same_subject(code, lesson) for slot_day, slot_period, code in dropped if code)


def exams_on_lessons(collected, entries, child_key):
    by_slot = {}
    for entry in entries or ():
        if entry.get("child_key") != child_key:
            continue
        day = holidays.parse_day(entry.get("date"))
        if day is None:
            continue
        by_slot.setdefault((day, int(entry.get("period") or 0)), []).append(entry)
    attached = {}
    for identity, (day, lesson) in collected.items():
        for entry in by_slot.get((day, int(lesson.get("period") or 0)), ()):
            if marks.same_subject(entry.get("subject_code"), lesson):
                attached[identity] = entry
                break
    return attached


def lesson_minutes(config, period, slot):
    own = period_grid.own_duration(config, period)
    if own is not None:
        return own
    for _, lesson in slot:
        start = period_grid.minutes_of(lesson.get("start_time"))
        end = period_grid.minutes_of(lesson.get("end_time"))
        if start is not None and end is not None and end > start:
            return end - start
    return LESSON_MINUTES


def lesson_start_of(slot):
    for _, lesson in slot:
        value = clock_text(lesson.get("start_time"))
        if value:
            return value
    return ""


def timetable_events(
    language, tag, collected, day_map, blocked, config=None, dropped=(), exams=None, shown=None
):
    settings = config or {}
    attached = exams or {}
    rendered = shown if shown is not None else set()
    off = set(dropped)
    events = []
    unscheduled = {}
    for (day, period), slot in sorted(_grouped_lessons(collected).items()):
        if blocked_on(blocked, day) or (day_map.get(day.isoformat()) or {}).get("overrides_lessons"):
            continue
        start_time = configured_time(settings, period) or lesson_start_of(slot)
        minutes = lesson_minutes(settings, period, slot)
        for index, (identity, lesson) in enumerate(slot):
            own_drop = lesson_dropped(off, day, lesson)
            uid = f"{tag}-{day.strftime('%Y%m%d')}-p{period}-{index}@{UID_DOMAIN}"
            if not start_time:
                unscheduled.setdefault(day, []).append(lesson)
                continue
            shown = dict(lesson, change_kind="cancelled") if own_drop else lesson
            exam = attached.get(identity)
            if exam is not None:
                rendered.add(exam.get("id"))
            start = lesson_start(day, start_time)
            description = lesson_description(language, shown, day, len(slot), start_time, exam, minutes)
            if own_drop:
                notice = _translated(language, OWN_DROP_NOTICE_KEY)
                if notice:
                    description = "\n".join([description, notice])
            events.append(
                FeedEvent(
                    uid=uid,
                    summary=lesson_summary(language, shown, exam),
                    description=description,
                    location=lesson.get("room") or "",
                    start=start,
                    end=start + timedelta(minutes=minutes),
                    all_day=False,
                    transparent=shown.get("change_kind") == "cancelled",
                    color=subject_color(settings, lesson),
                    category=subject_category(language, lesson),
                    cancelled=shown.get("change_kind") == "cancelled",
                    subject_code=str(lesson.get("subject_code") or ""),
                    subject=subject_of(language, lesson),
                    teacher=str(field_value(shown, "teacher") or ""),
                    substitution=bool(shown.get("change_kind")) and shown.get("change_kind") != "cancelled",
                    moved=move_direction(shown),
                )
            )
    events.extend(_unscheduled_events(language, tag, unscheduled))
    return events


def _unscheduled_events(language, tag, unscheduled):
    events = []
    for day, lessons in sorted(unscheduled.items()):
        rows = [_text(language, "calendar.notice.unscheduled.description")]
        rows.extend(lesson_summary(language, lesson) for lesson in lessons)
        events.append(
            FeedEvent(
                uid=f"{tag}-{day.strftime('%Y%m%d')}-unscheduled@{UID_DOMAIN}",
                summary=_text(language, "calendar.notice.unscheduled.summary"),
                description="\n".join(rows),
                location="",
                start=day,
                end=day + timedelta(days=1),
                all_day=True,
                transparent=True,
                kind=NOTICE_KIND,
            )
        )
    return events


def mark_window(today):
    return today - timedelta(days=MARK_DAYS_BACK), today + timedelta(days=HOLIDAY_DAYS_AHEAD)


def mark_subject(language, config, entry):
    code = str(entry.get("subject_code") or "")
    subjects = config.get("subjects") or {}
    stored = subjects.get(code)
    label = stored.get("label") if isinstance(stored, dict) else ""
    return subject_of(language, {"subject_code": code, "subject_label": label or ""})


def _mark_color(config, entry):
    subjects = config.get("subjects") or {}
    stored = subjects.get(str(entry.get("subject_code") or ""))
    return subject_base(stored.get("color") or "") if isinstance(stored, dict) else ""


def mark_summary(language, config, entry):
    subject = mark_subject(language, config, entry)
    period = int(entry.get("period") or 0)
    name = str(entry.get("name") or "")
    variables = {"subject": subject, "period": period, "name": name}
    rendered = _translated(
        language, MARK_SUMMARY_NAMED_KEY if name else MARK_SUMMARY_KEY, variables
    )
    if rendered:
        return rendered
    plain = _text(
        language, "calendar.event.summary.noTeacher", {"period": period, "subject": subject}
    )
    return _text(
        language,
        "calendar.event.summary.prefixed",
        {"prefix": name or MARK_FALLBACK_PREFIX, "title": plain},
    )


def mark_description(language, config, entry, day, start_time, lesson):
    none_text = _text(language, "common.none")
    rows = [_detail_line(language, "calendar.detail.date", _date(language, day))]
    if start_time:
        opening, closing = _lesson_time_range(start_time)
        rows.append(
            _detail_line(
                language,
                "calendar.detail.time",
                _text(language, "calendar.detail.timeRange", {"start": opening, "end": closing}),
            )
        )
    rows.append(
        _detail_line(
            language,
            "timetable.fact.period",
            _text(
                language,
                "timetable.fact.periodValue",
                {"period": int(entry.get("period") or 0)},
            ),
        )
    )
    rows.append(
        _detail_line(language, "timetable.field.subject", mark_subject(language, config, entry))
    )
    if lesson is not None:
        rows.append(
            _detail_line(
                language, "timetable.field.teacher", field_value(lesson, "teacher") or none_text
            )
        )
        rows.append(
            _detail_line(language, "timetable.field.room", field_value(lesson, "room") or none_text)
        )
        status_key = _status_key(lesson)
        if status_key:
            rows.append(_detail_line(language, "calendar.detail.status", _text(language, status_key)))
    notice = _translated(language, MARK_NOTICE_KEY)
    if notice:
        rows.append(notice)
    return "\n".join(rows)


def mark_events(language, config, snapshot, entries, child_key, today, now_epoch, skip=()):
    start, end = mark_window(today)
    times = config.get("period_times") or {}
    events = []
    taken = set(skip)
    for entry in entries:
        if entry.get("child_key") != child_key:
            continue
        if entry.get("id") in taken:
            continue
        if not marks.in_range(entry, start, end):
            continue
        day = holidays.parse_day(entry.get("date"))
        start_time = clock_text(times.get(str(int(entry.get("period") or 0))))
        lesson = marks.resolved_lesson(snapshot, entry, now_epoch)
        summary = mark_summary(language, config, entry)
        description = mark_description(language, config, entry, day, start_time, lesson)
        uid = f"mark-{entry.get('id', '')}@{UID_DOMAIN}"
        location = (lesson or {}).get("room") or ""
        if start_time:
            opening = lesson_start(day, start_time)
            begin = opening
            minutes = lesson_minutes(config, entry.get("period"), [(None, lesson)] if lesson else [])
            finish = opening + timedelta(minutes=minutes)
            all_day = False
        else:
            begin = day
            finish = day + timedelta(days=1)
            all_day = True
        events.append(
            FeedEvent(
                uid=uid,
                summary=summary,
                description=description,
                location=location,
                start=begin,
                end=finish,
                all_day=all_day,
                transparent=False,
                color=_mark_color(config, entry),
                category=mark_subject(language, config, entry),
                subject_code=str(entry.get("subject_code") or ""),
                subject=mark_subject(language, config, entry),
                name=str(entry.get("name") or ""),
            )
        )
    return events


def stored_absences(snapshot, child_id):
    child = ((snapshot or {}).get("children") or {}).get(child_id) or {}
    entries = child.get("absences")
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def absence_is_settled(entry):
    status = str(entry.get("status") or "")
    if status == "accepted":
        return True
    return status == "" and str(entry.get("kind") or "") == ABSENCE_KIND_SICK


def _safe_text(value, config):
    text = " ".join(str(value or "").split())
    if not text or label_carries_child_name(text, config):
        return ""
    return text


def absence_summary(language, entry):
    kind = _optional_text(language, entry.get("label_key")) or _text(
        language, "absence.entry.fallback"
    )
    target = _optional_text(language, entry.get("target_key"))
    if not target:
        return kind
    return _text(language, "calendar.event.summary.prefixed", {"prefix": kind, "title": target})


def _absence_period(entry, name):
    value = entry.get(name)
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def absence_description(language, config, entry, first, last):
    rows = [
        _detail_line(
            language,
            "absence.fact.range",
            _date(language, first)
            if first == last
            else _text(
                language,
                "calendar.detail.dateRange",
                {"start": _date(language, first), "end": _date(language, last)},
            ),
        )
    ]
    opening = _absence_period(entry, "from_period")
    closing = _absence_period(entry, "till_period")
    if opening is not None and closing is not None:
        rows.append(
            _detail_line(
                language,
                "absence.fact.hours",
                _text(language, "absence.fact.hoursRange", {"from": opening, "till": closing}),
            )
        )
    status_key = ABSENCE_STATUS_KEYS.get(str(entry.get("status") or ""))
    if status_key:
        rows.append(_detail_line(language, "absence.fact.status", _text(language, status_key)))
    subject = _safe_text(entry.get("subject"), config)
    if subject:
        rows.append(_detail_line(language, "absence.fact.subject", subject))
    comment = _safe_text(entry.get("comment"), config)
    if comment:
        rows.append(_detail_line(language, "absence.fact.comment", comment))
    return "\n".join(rows)


def absence_events(language, tag, config, snapshot, child_id, today):
    start, end = mark_window(today)
    times = config.get("period_times") or {}
    events = []
    for entry in stored_absences(snapshot, child_id):
        if not absence_is_settled(entry):
            continue
        first = holidays.parse_day(entry.get("from_date"))
        last = holidays.parse_day(entry.get("till_date")) or first
        if first is None:
            continue
        if last < first:
            last = first
        if last < start or first > end:
            continue
        opening = _absence_period(entry, "from_period")
        closing = _absence_period(entry, "till_period")
        begin_time = clock_text(times.get(str(opening))) if opening is not None else ""
        end_time = clock_text(times.get(str(closing))) if closing is not None else ""
        uid = f"{tag}-absence-{entry.get('kind', '')}-{entry.get('id', '')}@{UID_DOMAIN}"
        summary = absence_summary(language, entry)
        description = absence_description(language, config, entry, first, last)
        if first == last and begin_time and end_time:
            begin = lesson_start(first, begin_time)
            finish = lesson_start(first, end_time) + timedelta(minutes=lesson_minutes(config, closing, []))
            if finish <= begin:
                finish = begin + timedelta(minutes=lesson_minutes(config, opening, []))
            all_day = False
        else:
            begin = first
            finish = last + timedelta(days=1)
            all_day = True
        events.append(
            FeedEvent(
                uid=uid,
                summary=summary,
                description=description,
                location="",
                start=begin,
                end=finish,
                all_day=all_day,
                transparent=all_day,
                kind=str(entry.get("kind") or ""),
            )
        )
    return events


def free_spans(day_map, start, end, kind):
    spans = []
    current = None
    day = start
    while day <= end:
        info = day_map.get(day.isoformat()) or {}
        matches = (
            bool(info.get("free"))
            and bool(info.get("overrides_lessons"))
            and info.get("kind") == kind
        )
        if not matches:
            if current:
                spans.append(current)
                current = None
            day += timedelta(days=1)
            continue
        marker = info.get("period_id") or ""
        if current and current["marker"] == marker and current["end"] + timedelta(days=1) == day:
            current["end"] = day
        else:
            if current:
                spans.append(current)
            current = {
                "marker": marker,
                "start": day,
                "end": day,
                "name": info.get("name") or "",
                "name_key": info.get("name_key") or "",
            }
        day += timedelta(days=1)
    if current:
        spans.append(current)
    return spans


def _span_title(language, span, kind):
    return (
        _optional_text(language, span["name_key"])
        or span["name"]
        or _text(language, HOLIDAY_FALLBACK_KEYS[kind])
    )


def holiday_spans(language, day_map, start, end, kind):
    return [
        {"name": _span_title(language, span, kind), "start": span["start"], "end": span["end"]}
        for span in free_spans(day_map, start, end, kind)
    ]


def holiday_events(language, tag, day_map, start, end, kind, split_days):
    events = []
    for span in free_spans(day_map, start, end, kind):
        title = _span_title(language, span, kind)
        pieces = (
            [(day, day) for day in _days_between(span["start"], span["end"])]
            if split_days
            else [(span["start"], span["end"])]
        )
        for first, last in pieces:
            events.append(
                FeedEvent(
                    uid=f"{tag}-holiday-{kind}-{first.isoformat()}-{last.isoformat()}@{UID_DOMAIN}",
                    summary=title,
                    description=_detail_line(
                        language,
                        "calendar.detail.date",
                        _text(
                            language,
                            "calendar.detail.dateRange",
                            {"start": _date(language, first), "end": _date(language, last)},
                        )
                        if last != first
                        else _date(language, first),
                    ),
                    location="",
                    start=first,
                    end=last + timedelta(days=1),
                    all_day=True,
                    transparent=True,
                )
            )
    return events


def school_calendar_events(language, snapshot, school_id, listed=None):
    entry = ((snapshot or {}).get("schools") or {}).get(school_id) or {}
    events = []
    for item in (entry.get("events") or []) if listed is None else listed:
        event = _school_feed_event(language, school_id, item) if isinstance(item, dict) else None
        if event is not None:
            events.append(event)
    return events


def _school_moment(text, all_day):
    value = str(text or "")
    try:
        if all_day:
            return date.fromisoformat(value[:10])
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment
    return berlin.local_from_epoch(int(moment.timestamp()))


def _school_feed_event(language, school_id, item):
    title = str(item.get("title") or "").strip()
    all_day = item.get("all_day") is True
    start = _school_moment(item.get("start"), all_day)
    if not title or start is None:
        return None
    end = _school_moment(item.get("end"), all_day)
    if all_day and (end is None or end <= start):
        end = start + timedelta(days=1)
    elif not all_day and (end is None or end < start):
        end = start
    details = []
    if item.get("calendar"):
        details.append(_detail_line(language, "calendar.detail.calendar", str(item["calendar"])))
    if item.get("description"):
        details.append(str(item["description"]))
    seed = "%s:%s:%s" % (school_id, item.get("uid") or title, item.get("start"))
    return FeedEvent(
        uid=f"school-{_short_tag(seed)}@{UID_DOMAIN}",
        summary=title,
        description="\n".join(details),
        location=str(item.get("location") or ""),
        start=start,
        end=end,
        all_day=all_day,
        transparent=all_day,
        category=str(item.get("category") or ""),
        kind=SCHOOL_EVENT_KIND,
        shared_with=tuple(item.get(SHARED_WITH) or ()),
    )


def _days_between(start, end):
    days = []
    day = start
    while day <= end:
        days.append(day)
        day += timedelta(days=1)
    return days


def _notice(language, tag, today, marker, summary_key, description_key, variables=None):
    return FeedEvent(
        uid=f"{tag}-notice-{marker}@{UID_DOMAIN}",
        summary=_text(language, summary_key),
        description=_text(language, description_key, variables),
        location="",
        start=today,
        end=today + timedelta(days=1),
        all_day=True,
        transparent=True,
        kind=NOTICE_KIND,
    )


def notice_events(language, tag, today, blocked, window, last_success, now_epoch):
    events = []
    span = blocked_span(blocked, window[0], window[1])
    if span:
        events.append(
            _notice(
                language,
                tag,
                today,
                "holidays",
                "calendar.notice.holidays.summary",
                "calendar.notice.holidays.description",
                {"start": _date(language, span[0]), "end": _date(language, span[1])},
            )
        )
    if not last_success:
        events.append(
            _notice(
                language,
                tag,
                today,
                "nodata",
                "calendar.notice.noData.summary",
                "calendar.notice.noData.description",
            )
        )
    elif now_epoch - last_success > STALE_AFTER_SECONDS:
        events.append(
            _notice(
                language,
                tag,
                today,
                "stale",
                "calendar.notice.stale.summary",
                "calendar.notice.stale.description",
                {"time": messages.stamp_in(language, berlin.local_from_epoch(last_success))},
            )
        )
    return events


OWN_KIND_KEYS = {
    own_entries.TYPE_CLUB: "periods.entry.type.club",
    own_entries.TYPE_APPOINTMENT: "periods.entry.type.appointment",
}
OWN_KIND_LABEL_KEY = "periods.entry.type"


def data_horizon(snapshot, child_id):
    child = (snapshot.get("children") or {}).get(child_id) or {}
    weeks = child.get("weeks") or {}
    spans = []
    for week in weeks.values() if isinstance(weeks, dict) else []:
        if not isinstance(week, dict):
            continue
        start = holidays.parse_day(week.get("start_date"))
        if start is None:
            continue
        end = holidays.parse_day(week.get("end_date"))
        spans.append((start, max(end or start, start + timedelta(days=WEEK_SPAN_DAYS))))
    return spans


def own_entry_events(language, tag, config, snapshot, child_id, day_map, blocked, window):
    entries = own_entries.entries_of(config)
    spans = data_horizon(snapshot, child_id)
    if not entries or not spans:
        return []
    first = max(window[0], min(start for start, _ in spans))
    last = min(window[1], max(end for _, end in spans))
    lessons = lessons_in_window(snapshot, child_id, first, last)
    by_day = {}
    for day, lesson in lessons.values():
        by_day.setdefault(day, []).append(lesson)
    raw_child = split_child_key(child_id)[1]
    profile = period_grid.profiles(config).get(raw_child) or {}

    def periods_on(day):
        if blocked_on(blocked, day) or (day_map.get(day.isoformat()) or {}).get("overrides_lessons"):
            return []
        if any(start <= day <= end for start, end in spans):
            return period_grid.regular_periods(by_day.get(day, [])).get(day.weekday(), [])
        return profile.get(day.weekday())

    def free_on(day):
        return blocked_on(blocked, day) or bool((day_map.get(day.isoformat()) or {}).get("free"))

    events = []
    rows = period_grid.resolve(config)
    for day, item in own_entries.feed_occurrences(entries, rows, raw_child, first, last, periods_on, free_on):
        entry = item["entry"]
        begin = datetime(day.year, day.month, day.day) + timedelta(minutes=item["start"])
        finish = datetime(day.year, day.month, day.day) + timedelta(minutes=item["end"])
        kind = _text(language, OWN_KIND_KEYS.get(entry.get("type"), OWN_KIND_KEYS[own_entries.TYPE_APPOINTMENT]))
        rows_text = [
            _detail_line(language, "calendar.detail.date", _date(language, day)),
            _detail_line(
                language,
                "calendar.detail.time",
                _text(language, "calendar.detail.timeRange", {"start": period_grid.clock_of(item["start"]), "end": period_grid.clock_of(item["end"])}),
            ),
            _detail_line(language, OWN_KIND_LABEL_KEY, kind),
        ]
        events.append(
            FeedEvent(
                uid=f"{tag}-{day.strftime('%Y%m%d')}-own-{entry.get('id')}@{UID_DOMAIN}",
                summary=str(entry.get("name") or kind),
                description="\n".join(rows_text),
                location="",
                start=begin,
                end=finish,
                all_day=False,
                transparent=False,
                category=kind,
                kind=COMPONENT_OWN_ENTRIES,
            )
        )
    return events


def calendar_name(language, subscription, config):
    label = subscription.get("label") or ""
    if label:
        return label
    child_id = subscription.get("child_key", "")
    first = child_first_name(child_name(config, child_id)) if child_id else connection_display_name(config)
    if first:
        return _text(language, CALENDAR_NAME_KEY, {"name": first})
    return _text(language, "calendar.name.fallback")


def build_events(
    subscription, config, snapshot, day_map, blocked, today, now_epoch, mark_entries=(),
    cancellation_entries=(), school_events=None,
):
    language = messages.normalize_language(config.get("language"))
    child_id = subscription.get("child_key", "")
    tag = subscription_tag(subscription)
    allowed = allowed_components(subscription)
    components = [name for name in subscription.get("components") or [] if name in allowed]
    window = lesson_window(today)
    events = []
    collected = (
        lessons_in_window(snapshot, child_id, window[0], window[1], config)
        if COMPONENT_TIMETABLE in components
        else {}
    )
    attached = (
        exams_on_lessons(collected, mark_entries, child_id) if COMPONENT_MARKS in components else {}
    )
    shown_exams = set()
    if COMPONENT_TIMETABLE in components:
        events.extend(
            timetable_events(
                language,
                tag,
                collected,
                day_map,
                blocked,
                config,
                dropped_slots(cancellation_entries, child_id),
                attached,
                shown_exams,
            )
        )
        events.extend(
            notice_events(
                language,
                tag,
                today,
                blocked,
                window,
                last_success(snapshot, child_id),
                now_epoch,
            )
        )
    if COMPONENT_MARKS in components:
        events.extend(
            mark_events(
                language,
                config,
                snapshot,
                mark_entries,
                child_id,
                today,
                now_epoch,
                skip=shown_exams,
            )
        )
    if COMPONENT_ABSENCES in components:
        events.extend(absence_events(language, tag, config, snapshot, child_id, today))
    if COMPONENT_OWN_ENTRIES in components:
        events.extend(own_entry_events(language, tag, config, snapshot, child_id, day_map, blocked, window))
    if COMPONENT_SCHOOL_EVENTS in components:
        events.extend(school_calendar_events(language, snapshot, owning_connection(subscription), school_events))
    holiday_end = today + timedelta(days=HOLIDAY_DAYS_AHEAD)
    if COMPONENT_SCHOOL_HOLIDAYS in components:
        events.extend(
            holiday_events(language, tag, day_map, window[0], holiday_end, holidays.KIND_SCHOOL, False)
        )
    if COMPONENT_PUBLIC_HOLIDAYS in components:
        events.extend(
            holiday_events(language, tag, day_map, window[0], holiday_end, holidays.KIND_PUBLIC, True)
        )
    events.sort(key=lambda event: (_sort_day(event.start).isoformat(), event.uid))
    return events


def _sort_day(value):
    return value.date() if isinstance(value, datetime) else value


def last_success(snapshot, child_id):
    child = (snapshot.get("children") or {}).get(child_id) or {}
    value = child.get("last_success")
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def content_hash(event):
    blob = "|".join(
        [
            event.uid,
            event.summary,
            event.description,
            event.location,
            _stamp(event.start),
            _stamp(event.end),
            "1" if event.all_day else "0",
            "1" if event.transparent else "0",
            event.color,
            event.category,
        ]
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _stamp(value):
    return value.isoformat()


def calendar_color(subscription):
    chosen = subscription.get("color") or ""
    if feed_ics.parse_hex_color(chosen) is None:
        return DEFAULT_CALENDAR_COLOR
    return chosen


def render(store, name, events, now, color=DEFAULT_CALENDAR_COLOR):
    stamp = feed_ics.format_utc(now)
    epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    blocks = []
    with _STATE_LOCK:
        state = store.load_calendar_state()
        changed = False
        for event in events:
            digest = content_hash(event)
            entry = state.get(event.uid)
            if not isinstance(entry, dict) or entry.get("hash") != digest or not entry.get("last_modified"):
                sequence = int(entry.get("seq", -1)) + 1 if isinstance(entry, dict) else 0
                entry = {"hash": digest, "seq": sequence, "last_modified": stamp, "seen_at": epoch}
                state[event.uid] = entry
                changed = True
            elif epoch - int(entry.get("seen_at") or 0) > STATE_TOUCH_SECONDS:
                entry["seen_at"] = epoch
                changed = True
            blocks.append(feed_ics.render_event(event, int(entry["seq"]), entry["last_modified"]))
        kept = {
            uid: entry
            for uid, entry in state.items()
            if isinstance(entry, dict) and epoch - int(entry.get("seen_at") or 0) <= STATE_RETENTION_SECONDS
        }
        if changed or len(kept) != len(state):
            store.save_calendar_state(kept)
    return feed_ics.render_calendar(name, blocks, color)


def _moment(now):
    return now or datetime.now(timezone.utc).replace(tzinfo=None)


def subscription_config(store, subscription):
    return config_for_connection(store, owning_connection(subscription))


def gather_events(subscription, store, holiday_calendar, now=None, open_without_region=False, accounts=()):
    moment = _moment(now)
    epoch = int(moment.replace(tzinfo=timezone.utc).timestamp())
    today = holidays.berlin_today(moment)
    config = subscription_config(store, subscription)
    window = lesson_window(today)
    payload = holiday_calendar.range_info(
        window[0], today + timedelta(days=HOLIDAY_DAYS_AHEAD), config, partial=True
    )
    blocked = lesson_block(payload, open_without_region)
    day_map = payload.get("days") or {}
    snapshot = store.load_calendar_snapshot()
    return build_events(
        subscription,
        config,
        snapshot,
        day_map,
        blocked,
        today,
        epoch,
        marks.entries_of(store.load_marks()),
        cancellations.entries_of(store.load_cancellations()),
        events_of_account(store, snapshot, owning_connection(subscription), accounts) if accounts else None,
    )


def build_feed(subscription, store, holiday_calendar, now=None):
    moment = _moment(now)
    events = gather_events(subscription, store, holiday_calendar, moment)
    config = subscription_config(store, subscription)
    language = messages.normalize_language(config.get("language"))
    return render(
        store,
        calendar_name(language, subscription, config),
        events,
        moment,
        calendar_color(subscription),
    )
