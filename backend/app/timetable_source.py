import json
import logging
import threading
from collections import namedtuple

from .child_service import connection_marker
from .iserv.dsa import REFUSED_STATUSES, SCHOOL_APP_EXPIRED_KEY, name_words, parse_period_slots
from .iserv.dsa_substitutions import NOT_ASKED, NOT_UNDERSTOOD, REGULAR_UNREAD, TOO_DIFFERENT, describe
from .iserv.dsa_timetable import parse_current_timetable
from .iserv.errors import DataError, LoginError, OutageError, TwoFactorError
from .refusals import REFUSAL_SECONDS
from .iserv.timetable import TIME_TABLE_SOURCE, TIMETABLE_SHAPE_KEY, display_rows, time_table_refusal
from .pageshape import visible_text
from .vocabulary import known_error_word
from .store import edit_config, is_own_profile

logger = logging.getLogger(__name__)

SOURCE_KEY = "timetable_source"
CHOICE_KEY = "timetable_choice"
SCHOOL_APP_SOURCE = "school-app"
RECHECK_SECONDS = 3600
SERVER_FAILURE_PAUSE_SECONDS = 600
MATCH_SECONDS = 600
ERROR_PAGE_DETAIL = "refusal"
WITHHELD_WHY = "the school app does not release the timetable"
REFUSED_WHY = "the school app refuses the timetable"
CHOSEN = "chosen"
COMPARED = "compared"
BOTH_KEY = "timetable_both"
ABSENT_OR_REFUSED = "refused"
MODULE_ABSENT = "absent"
UNREADABLE = "not readable"
UNKNOWN_OUTCOMES = (REGULAR_UNREAD, TOO_DIFFERENT, NOT_UNDERSTOOD)

Reading = namedtuple("Reading", "week source slots sources choice_missing", defaults=(None, ""))
WeekRequest = namedtuple("WeekRequest", "child_id child target marker raw_slots slots")


class Absent:
    def __init__(self, reason):
        self.reason = reason


def has_lessons(week):
    return bool(display_rows(week))


def _covered(words, others):
    return all(any(other.startswith(word) for other in others) for word in words)


def names_agree(first, second):
    one, two = name_words(first), name_words(second)
    if not one or not two:
        return True
    if len(one) == len(two):
        return _covered(one, two) or _covered(two, one)
    shorter, longer = (one, two) if len(one) < len(two) else (two, one)
    return _covered(shorter, longer)


def fresh_error(error):
    return DataError(str(error), message_key=error.message_key, detail=dict(error.detail))


def matching_option(options, child_id, name, listed_count):
    options = [option for option in options if option.child_id]
    by_id = [option for option in options if option.child_id == str(child_id)]
    if len(by_id) == 1:
        return by_id[0] if names_agree(by_id[0].name, name) else None
    wanted = name_words(name)
    if wanted:
        exact = [option for option in options if name_words(option.name) == wanted]
        if exact:
            return exact[0] if len(exact) == 1 else None
        wider = [option for option in options if wanted < name_words(option.name)]
        if wider:
            return wider[0] if len(wider) == 1 else None
    if len(options) == 1 and listed_count == 1 and names_agree(options[0].name, name):
        return options[0]
    return None


def unmatched_child(page, listed_count):
    return DataError(
        "no child of the time-table page matches the listed child",
        message_key=TIMETABLE_SHAPE_KEY,
        detail={
            "source": TIME_TABLE_SOURCE,
            "child_select": bool(page.select),
            "options": len(page.children),
            "listed_children": listed_count,
        },
    )


def diagnosis_text(error):
    detail = dict(getattr(error, "detail", None) or {})
    if detail.get(ERROR_PAGE_DETAIL):
        detail[ERROR_PAGE_DETAIL] = visible_text(str(detail[ERROR_PAGE_DETAIL]), known=known_error_word)
    return json.dumps(detail, sort_keys=True, ensure_ascii=True)


def _server_failure(error):
    status = (getattr(error, "detail", None) or {}).get("status")
    return isinstance(status, int) and status >= 500


def _yes_no(value):
    return "yes" if value else "no"


def change_total(week):
    return sum(1 for _, change in display_rows(week) if change and change.get("kind"))


def source_facts(week):
    facts = {"changes": change_total(week)}
    if getattr(week, "last_updated", None):
        facts["last_updated"] = str(week.last_updated)
    return facts


def school_facts(week):
    comparison = getattr(week, "substitutions", None)
    if comparison is not None and comparison.outcome in UNKNOWN_OUTCOMES:
        return {"changes": None}
    return source_facts(week)


def stored_choice(config):
    return TIME_TABLE_SOURCE if config.get(CHOICE_KEY) == TIME_TABLE_SOURCE else SCHOOL_APP_SOURCE


def school_app_refusal(error):
    detail = getattr(error, "detail", None) or {}
    return detail.get("source") == SCHOOL_APP_SOURCE and detail.get("status") in REFUSED_STATUSES


class TimetableSources:
    def __init__(self, connection):
        self.connection = connection
        self._lock = threading.Lock()
        self._checked_at = None
        self._matches = {}
        self._notes = {}
        self._vacations = None
        self._announced = False
        self._refused = False
        self._data_refusals = {}
        self._server_failures = {}
        self._delivered = set()
        self._alternatives = {}
        self._compare_paused = {}

    def reset(self):
        with self._lock:
            self._checked_at = None
            self._matches = {}
            self._notes = {}
            self._vacations = None
            self._announced = False
            self._refused = False
            self._data_refusals = {}
            self._server_failures = {}
            self._delivered = set()
            self._alternatives = {}
            self._compare_paused = {}

    def _note(self, key, message, *args, level=logging.INFO):
        now = self.connection.clock()
        with self._lock:
            stamp = self._notes.get((key, args))
            if stamp is not None and now - stamp < RECHECK_SECONDS:
                return
            self._notes[(key, args)] = now
        logger.log(level, "school#%s " + message, self.connection.id, *args)

    def _marker(self):
        return connection_marker(self.connection.store.load_config(), getattr(self.connection, "login_revision", None))

    def remembered(self):
        return self.connection.store.load_config().get(SOURCE_KEY) == TIME_TABLE_SOURCE

    def _store_source(self, value, why, marker):
        stored = []

        def change(config):
            if connection_marker(config) != marker:
                return
            stored.append(True)
            if (config.get(SOURCE_KEY) or "") != value:
                config[SOURCE_KEY] = value

        edit_config(self.connection.store, change)
        if stored:
            logger.info("school#%s timetable source: %s (%s)", self.connection.id, value or SCHOOL_APP_SOURCE, why)
        else:
            logger.info("school#%s timetable source not stored, the connection changed during the read", self.connection.id)

    def _recheck_due(self):
        now = self.connection.clock()
        with self._lock:
            due = self._checked_at is None or now - self._checked_at >= RECHECK_SECONDS
            announce = not self._announced
            self._announced = True
        if announce:
            logger.info(
                "school#%s timetable source time-table remembered, the school app is asked again once a day "
                "(%d s refusal window), at sign-in or when the modules are checked again",
                self.connection.id, REFUSAL_SECONDS,
            )
        return due

    def _slots(self):
        try:
            return self.connection._dsa().timetable_slots_or_raise()
        except Exception as error:
            logger.info("school#%s timetable slots unknown: %s", self.connection.id, type(error).__name__)
            return None

    def _school_week(self, target, course_ids, child_id=""):
        try:
            school = self.connection._school_timetable(target, course_ids)
        except DataError as error:
            if school_app_refusal(error):
                self._note_refusal()
            raise
        with self._lock:
            self._checked_at = self.connection.clock()
            self._vacations = list(getattr(school, "vacations", None) or [])
            self._refused = False
        comparison = getattr(school, "substitutions", None)
        if comparison is not None and (comparison.outcome != NOT_ASKED or comparison.marked):
            self._note("substitutions", "child#%s substitutions for the week of %s: %s", child_id, school.start_date, describe(comparison))
        return school

    def _note_refusal(self):
        with self._lock:
            self._checked_at = self.connection.clock()
            self._refused = True

    def _school_app_refused(self):
        with self._lock:
            return self._refused

    def _time_table_reading(self, week, slots):
        with self._lock:
            vacations = list(self._vacations or [])
        week.vacations = vacations
        return Reading(week, TIME_TABLE_SOURCE, slots)

    def _own_reading(self, child_id, child, target):
        raw_slots = self._slots()
        slots = parse_period_slots(raw_slots) if raw_slots is not None else None
        course_ids = child.get("course_ids")
        week = self._school_week(target, course_ids, child_id) if course_ids else parse_current_timetable({}, target)
        return Reading(week, SCHOOL_APP_SOURCE, slots)

    def read(self, child_id, child, target, compare=False):
        if is_own_profile(child):
            return self._own_reading(child_id, child, target)
        course_ids = (child or {}).get("course_ids")
        if not course_ids:
            client = self.connection._session()
            chosen = self.connection._child_service.timetable_page_id(child_id)
            if self.connection._child_service.ids_from_school_account():
                matched = self._reported(client, lambda: self._time_table_id(client, str(child_id), child))
                chosen = chosen if matched is None else matched
            return Reading(self._read_week(client, chosen, target), TIME_TABLE_SOURCE, None)
        marker = self._marker()
        raw_slots = self._slots()
        slots = parse_period_slots(raw_slots) if raw_slots is not None else None
        request = WeekRequest(child_id, child, target, marker, raw_slots, slots)
        remembered = self.remembered()
        if self.connection.school_app_timetable_withheld():
            self._note("withheld", "school app does not release the timetable, trying the time-table module")
            reading = self._instead_of_school_app(request, remembered, WITHHELD_WHY)
            if reading is not None:
                return reading
            remembered = False
        if remembered and (not raw_slots or self._school_app_refused()) and not self._recheck_due():
            week = self._time_table_week(request)
            if week is not None:
                return self._time_table_reading(week, slots)
            self._forget_time_table(request)
            remembered = False
        try:
            school = self._school_week(target, course_ids, child_id)
        except DataError as error:
            if not school_app_refusal(error):
                raise
            self._note("refused", "school app refuses the timetable (%s), trying the time-table module", error.detail.get("status"))
            reading = self._instead_of_school_app(request, remembered, REFUSED_WHY)
            if reading is None:
                raise error
            return reading
        reading = self._after_school_week(request, school, remembered)
        if reading.source != SCHOOL_APP_SOURCE:
            return reading
        if stored_choice(self.connection.store.load_config()) == TIME_TABLE_SOURCE:
            return self._chosen_time_table(request, reading, school)
        if not compare or not has_lessons(school):
            return reading
        other = self._alternative(request, school)
        if other is None:
            return reading
        return reading._replace(sources={SCHOOL_APP_SOURCE: school_facts(school), TIME_TABLE_SOURCE: other})

    def _chosen_time_table(self, request, reading, school):
        week, failure = self._attempt(request, CHOSEN)
        if week is None:
            self._note("choice-missing", "chosen timetable source time-table %s, showing the school app", failure)
            return reading._replace(choice_missing=failure)
        self._remember_both(request.marker, True)
        week.vacations = list(getattr(school, "vacations", None) or [])
        sources = {SCHOOL_APP_SOURCE: school_facts(school), TIME_TABLE_SOURCE: source_facts(week)}
        return Reading(week, TIME_TABLE_SOURCE, request.slots, sources, "")

    def _alternative(self, request, school):
        key = (request.marker, str(request.child_id), str(school.start_date))
        now = self.connection.clock()
        child_pause = (request.marker, str(request.child_id))
        with self._lock:
            known = self._alternatives.get(key)
            paused = [self._compare_paused.get(entry) for entry in ((request.marker, ""), child_pause)]
        if known is not None and now - known[0] < RECHECK_SECONDS:
            return known[1]
        if any(stamp is not None and now - stamp < REFUSAL_SECONDS for stamp in paused):
            return None
        week, failure = self._attempt(request, COMPARED)
        facts = source_facts(week) if week is not None and has_lessons(week) else None
        with self._lock:
            self._alternatives[key] = (now, facts)
            if failure == MODULE_ABSENT:
                self._compare_paused[(request.marker, "")] = now
            elif failure == ABSENT_OR_REFUSED:
                self._compare_paused[child_pause] = now
        if facts is not None:
            self._remember_both(request.marker, True)
        elif failure == MODULE_ABSENT:
            self._remember_both(request.marker, False)
        return facts

    def _attempt(self, request, purpose):
        try:
            week = self._time_table_week(request)
        except (LoginError, TwoFactorError):
            raise
        except OutageError as error:
            if purpose == CHOSEN:
                raise
            self._note("optional", "time-table module %s, outage: %s", purpose, type(error).__name__)
            return None, UNREADABLE
        except DataError as error:
            if time_table_refusal(error):
                return None, ABSENT_OR_REFUSED
            self._note("optional", "time-table module %s, not readable: %s", purpose, error.message_key or type(error).__name__)
            return None, UNREADABLE
        except Exception as error:
            self._note("optional", "time-table module %s, not understood: %s", purpose, type(error).__name__, level=logging.WARNING)
            return None, UNREADABLE
        if week is None:
            return None, MODULE_ABSENT if self._module_absent(request.child_id) else ABSENT_OR_REFUSED
        return week, ""

    def _module_absent(self, child_id):
        known = self._cached_match(str(child_id), self.connection.clock())
        return known is not None and isinstance(known[1], Absent)

    def _remember_both(self, marker, value):
        def change(config):
            if connection_marker(config) == marker and bool(config.get(BOTH_KEY)) != value:
                config[BOTH_KEY] = value

        if bool(self.connection.store.load_config().get(BOTH_KEY)) != value:
            edit_config(self.connection.store, change)

    def _after_school_week(self, request, school, remembered):
        if remembered and request.raw_slots:
            self._store_source("", "the school app lists lesson slots", request.marker)
            remembered = False
        if has_lessons(school):
            if remembered:
                self._store_source("", "the school app lists lessons", request.marker)
            return Reading(school, SCHOOL_APP_SOURCE, request.slots)
        slot_count = "unknown" if request.raw_slots is None else len(request.raw_slots)
        if request.raw_slots:
            self._note(
                "empty", "school app timetable empty (entries 0, slots %s) for the week of %s, no lessons that week",
                slot_count, school.start_date,
            )
            return Reading(school, SCHOOL_APP_SOURCE, request.slots)
        self._note("fallback", "school app timetable empty (entries 0, slots %s), trying the time-table module", slot_count)
        return self._instead_of_empty_school_week(request, school, remembered)

    def _instead_of_empty_school_week(self, request, school, remembered):
        week_key = school.start_date
        week = self._time_table_week(request)
        if week is None:
            self._note("absent", "the week of %s has no lessons", week_key)
            if remembered:
                self._forget_time_table(request)
            return Reading(school, SCHOOL_APP_SOURCE, request.slots)
        if has_lessons(week) and not remembered:
            self._store_source(TIME_TABLE_SOURCE, "the school app lists no lessons and no slots", request.marker)
            remembered = True
        if not remembered:
            self._note("empty-both", "time-table module lists no lessons either, the week of %s has no lessons", week_key)
            return Reading(school, SCHOOL_APP_SOURCE, request.slots)
        return self._chosen(request, week, week_key)

    def _instead_of_school_app(self, request, remembered, why):
        week = self._time_table_week(request)
        if week is None:
            if remembered:
                self._forget_time_table(request)
            return None
        if not remembered:
            self._store_source(TIME_TABLE_SOURCE, why, request.marker)
        return self._chosen(request, week, week.start_date)

    def _forget_time_table(self, request):
        self._store_source("", "the time-table module is absent", request.marker)

    def _chosen(self, request, week, week_key):
        self._note("chosen", "timetable source time-table chosen for the week of %s", week_key)
        return self._time_table_reading(week, request.slots)

    def _time_table_week(self, request):
        client = self.connection._session()
        chosen = self._reported(client, lambda: self._time_table_id(client, str(request.child_id), request.child))
        if chosen is None:
            return None
        try:
            return self._read_week(client, chosen, request.target)
        except DataError as error:
            if time_table_refusal(error):
                return None
            raise

    def _reported(self, client, step):
        try:
            return step()
        except OutageError:
            raise
        except DataError as error:
            if time_table_refusal(error):
                self._note(
                    "data-refused",
                    "time-table data refused for this account (status %s), no timetable released",
                    error.detail.get("status"),
                )
                raise
            if error.message_key == SCHOOL_APP_EXPIRED_KEY:
                self.connection._forget_session(client)
            self._note(
                "unreadable",
                "time-table module unreadable (%s): %s",
                error.message_key or type(error).__name__, diagnosis_text(error),
                level=logging.WARNING,
            )
            raise

    def _read_week(self, client, chosen, target):
        refusal = (
            self._still_known(self._data_refusals, chosen, RECHECK_SECONDS)
            or self._still_known(self._server_failures, (chosen, str(target)), SERVER_FAILURE_PAUSE_SECONDS)
        )
        if refusal is not None:
            raise fresh_error(refusal)
        try:
            week = self._reported(client, lambda: self._week_answer(client, chosen, target))
        except DataError as error:
            with self._lock:
                if time_table_refusal(error):
                    self._data_refusals[chosen] = (self.connection.clock(), error)
                elif _server_failure(error):
                    self._server_failures[(chosen, str(target))] = (self.connection.clock(), error)
            raise
        with self._lock:
            self._data_refusals.pop(chosen, None)
            self._server_failures.pop((chosen, str(target)), None)
            self._delivered.add(chosen)
        answer = getattr(week, "answer", None) or {}
        self._note(
            "data",
            "time-table data answered %s %s, lessons %d for the week of %s",
            answer.get("status", "-"), answer.get("content_type") or "-", len(display_rows(week)), week.start_date,
        )
        return week

    def _week_answer(self, client, chosen, target):
        try:
            return client.read_time_table_week(chosen, target)
        except DataError as error:
            if not time_table_refusal(error):
                raise
            with self._lock:
                delivered = chosen in self._delivered
            if not delivered:
                raise
            raise DataError(str(error), message_key=TIMETABLE_SHAPE_KEY, detail=dict(error.detail)) from error

    def _still_known(self, table, key, seconds):
        now = self.connection.clock()
        with self._lock:
            known = table.get(key)
        if known is None or now - known[0] >= seconds:
            return None
        return known[1]

    def _cached_match(self, child_id, now):
        with self._lock:
            known = self._matches.get(child_id)
        if known is None or now - known[0] > MATCH_SECONDS:
            return None
        return known

    def _remember_match(self, child_id, now, outcome):
        with self._lock:
            self._matches[child_id] = (now, outcome)

    def _time_table_id(self, client, child_id, child):
        now = self.connection.clock()
        known = self._cached_match(child_id, now)
        if known is not None:
            outcome = known[1]
            if isinstance(outcome, DataError):
                raise fresh_error(outcome)
            return None if isinstance(outcome, Absent) else outcome
        page = client.read_time_table_page()
        if page.absent:
            self._note("module-absent", "time-table module absent for this account (%s)", page.absent)
            self._remember_match(child_id, now, Absent(page.absent))
            return None
        listed = self.connection._child_service.listed_count()
        chosen = None
        if page.select:
            option = matching_option(page.children, child_id, (child or {}).get("name"), listed)
            chosen = option.child_id if option is not None else None
        elif listed == 1:
            chosen = ""
        logger.info(
            "school#%s time-table child select: %s, options %d, listed children %d, matched %s",
            self.connection.id, "present" if page.select else "none", len(page.children), listed, _yes_no(chosen is not None),
        )
        if chosen is None:
            failure = unmatched_child(page, listed)
            self._remember_match(child_id, now, failure)
            raise failure
        self._remember_match(child_id, now, chosen)
        return chosen
