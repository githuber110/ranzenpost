import copy
import hashlib
import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field

from .dsa_timetable import course_filter, query_date
from .absences import ATTACHMENT_FIELD_NAME, BODY_JSON, form_fields
from .errors import DataError, RATE_LIMIT_STATUS, rate_limit_outage
from .html import clean_html
from .query import query_key

API_ROOT = "/iserv/dieschulapp/api/1.0"
CURRENT_TIMETABLE_PATH = "current-timetable/"
LESSON_FILTER = "type:is(lesson)"
SCHOOL_APP_UNREADABLE_KEY = "api.schoolApp.unreadable"
SCHOOL_APP_EXPIRED_KEY = "api.schoolApp.sessionExpired"
CHILDREN_FIELDS = ",".join(
    (
        "id", "displayname", "forename", "surname", "roles",
        "children", "children.id", "children.displayname", "children.forename", "children.surname",
        "children.mainCourse", "children.mainCourse.id", "children.mainCourse.name",
        "children.mainCourse.externalId",
        "children.courses", "children.courses.id", "children.courses.name", "children.courses.type",
    )
)
ROLE_NAME_KEYS = ("name", "role", "slug")
TEACHER_ROLE_WORDS = ("teacher", "lehr")
OWN_ACCOUNT_FIELDS = ",".join(
    (
        "id", "displayname", "forename", "surname", "roles",
        "mainCourse", "mainCourse.id", "mainCourse.name",
        "courses", "courses.id", "courses.name", "courses.type",
        "children", "children.id",
    )
)
PINBOARD_FIELDS = (
    "id,title,staticFiles,studentsAndGuardiansCanCreateTiles,author,"
    "columns,columns.tiles"
)
PINBOARD_PARAMS = {"fields": PINBOARD_FIELDS}
REFUSED_STATUSES = (403,)
GONE_STATUSES = (403, 404)
PROJECTION_PARAMS = ("fields",)
SICK_NOTE_SELECTION_PATH = "sickNotes/userSelection/"
TIMETABLE_SETTING = "timetable_availableForGuardiansAndStudents"
SUBSTITUTIONS_SETTING = "substitutions_availableForGuardiansAndStudents"
EXPIRED_STATUS = 401
NAME_WORD_CATEGORIES = ("L", "M", "N")
SHARED_READ_PATHS = ("timetable-slots/", "school-settings/")
SHARED_READ_SECONDS = 120
REGULAR_PLAN_SECONDS = 2 * 3600
REGULAR_PLAN_TIMEOUT = 10


def _sick_note_filter(since=None):
    return {"filterBy": f"sickTillDateAsString:greaterOrEqualThan({since})"} if since else None


def _request_filter(student_id=None):
    params = {"filterBy": "initiatingRepeatRequest:is(null)"}
    if student_id:
        params = {"filterBy": [params["filterBy"], f"student.id:is({student_id})"]}
    return params


@dataclass(frozen=True)
class Attachment:
    id: int
    filename: str
    extension: str
    mimetype: str
    size: int
    file: str = ""
    created_at: object = None
    updated_at: object = None
    image_width: object = None
    image_height: object = None


@dataclass
class Tile:
    id: int
    title: str
    text: str
    color: str
    owner: str
    attachments: list = field(default_factory=list)


@dataclass
class PinboardColumn:
    id: int
    title: str
    tiles: list = field(default_factory=list)


@dataclass
class Pinboard:
    id: int
    title: str
    columns: list = field(default_factory=list)
    attachments: list = field(default_factory=list)
    author: str = ""
    students_can_create_tiles: bool = False


def normalize_class(value):
    if isinstance(value, dict):
        value = value.get("externalId") or value.get("name") or ""
    token = re.split(r"[.\s]+", str(value).strip())
    token = token[-1] if token else ""
    token = token.upper()
    token = re.sub(r"^0+(?=\d)", "", token)
    return token


def name_words(name):
    text = unicodedata.normalize("NFC", unicodedata.normalize("NFC", str(name or "")).casefold())
    spaced = "".join(char if unicodedata.category(char)[0] in NAME_WORD_CATEGORIES else " " for char in text)
    return frozenset(spaced.split())


def names_one_child(name, known):
    words = name_words(name)
    owners = {child_id for child_id, child_words in known if words and (words <= child_words or child_words <= words)}
    return len(owners) == 1


def parse_students(payload):
    students = []
    for entry in payload or []:
        raw_main_course = entry.get("mainCourse") or {}
        main_course = raw_main_course if isinstance(raw_main_course, dict) else {}
        students.append(
            {
                "id": entry.get("id"),
                "name": entry.get("displayname") or f"{entry.get('forename', '')} {entry.get('surname', '')}".strip(),
                "class_name": normalize_class(raw_main_course),
                "class_full": main_course.get("name") or "",
                "class_code": main_course.get("externalId") or "",
            }
        )
    return students


def _full_name(entry):
    forename = str(entry.get("forename") or "").strip()
    surname = str(entry.get("surname") or "").strip()
    if forename and surname:
        return f"{forename} {surname}"
    return str(entry.get("displayname") or forename or surname or "").strip()


def _course_ids(entry):
    return sorted(
        {
            int(course.get("id"))
            for course in entry.get("courses") or []
            if isinstance(course, dict) and course.get("id") is not None
        }
    )


def _role_name(role):
    if isinstance(role, str):
        return role.casefold()
    if isinstance(role, dict):
        for key in ROLE_NAME_KEYS:
            if isinstance(role.get(key), str):
                return role[key].casefold()
    return ""


def account_roles(payload):
    roles = payload.get("roles") if isinstance(payload, dict) else None
    return [name for name in (_role_name(role) for role in roles) if name] if isinstance(roles, list) else []


def parse_own_account(payload):
    if not isinstance(payload, dict) or payload.get("id") is None:
        return None
    main_course = payload.get("mainCourse") if isinstance(payload.get("mainCourse"), dict) else {}
    return {
        "account_id": str(payload["id"]),
        "name": " ".join(str(payload.get("displayname") or "").split()) or _full_name(payload),
        "class_name": normalize_class(main_course),
        "course_ids": _course_ids(payload),
        "roles": account_roles(payload),
        "has_children": bool(payload.get("children")),
    }


def parse_children_from_me(payload):
    children = []
    for entry in (payload or {}).get("children") or []:
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        raw_main_course = entry.get("mainCourse") or {}
        main_course = raw_main_course if isinstance(raw_main_course, dict) else {}
        name = _full_name(entry)
        if not name:
            continue
        children.append(
            {
                "child_id": str(entry.get("id")),
                "student_id": entry.get("id"),
                "name": name,
                "class_name": normalize_class(raw_main_course),
                "class_full": main_course.get("name") or "",
                "class_code": main_course.get("externalId") or "",
                "course_ids": _course_ids(entry),
            }
        )
    return children


def student_for_name(students, name):
    target = name_words(name)
    if not target:
        return None
    matches = [student for student in students or [] if name_words(student.get("name")) == target]
    return matches[0] if len(matches) == 1 else None


def parse_school(payload):
    entry = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(entry, dict) or not entry:
        return {}
    return {
        "id": entry.get("id"),
        "name": entry.get("name") or "",
        "street": entry.get("street") or "",
        "postal_code": entry.get("zip") or "",
        "town": entry.get("town") or "",
        "country": entry.get("country") or "",
    }


def parse_period_times(slots):
    times = {}
    for slot in slots or []:
        number = slot.get("number")
        start = slot.get("startTime")
        if number is not None and start:
            times[str(number)] = start
    return times


def parse_period_slots(slots):
    parsed = {}
    for slot in slots or []:
        number = slot.get("number")
        start = slot.get("startTime")
        if number is not None and start:
            parsed[str(number)] = {"start": start, "end": slot.get("endTime") or ""}
    return parsed


def _parse_attachments(items):
    result = []
    for item in items or []:
        result.append(
            Attachment(
                id=item.get("id"),
                filename=item.get("originalFilename") or item.get("filename") or "",
                extension=item.get("extension") or "",
                mimetype=item.get("mimetype") or "",
                size=item.get("size") or 0,
                file=item.get("filename") or "",
                created_at=item.get("createdAt"),
                updated_at=item.get("updatedAt"),
                image_width=item.get("imageWidth"),
                image_height=item.get("imageHeight"),
            )
        )
    return result


def parse_pinboards(payload):
    boards = []
    for entry in payload or []:
        columns = []
        for column in entry.get("columns") or []:
            tiles = []
            for tile in column.get("tiles") or []:
                owner = tile.get("owner") or {}
                tiles.append(
                    Tile(
                        id=tile.get("id"),
                        title=tile.get("title") or "",
                        text=clean_html(tile.get("text")),
                        color=tile.get("color") or "",
                        owner=owner.get("displayname") or "",
                        attachments=_parse_attachments(tile.get("staticFiles")),
                    )
                )
            columns.append(PinboardColumn(id=column.get("id"), title=column.get("title") or "", tiles=tiles))
        author = entry.get("author")
        author = author if isinstance(author, dict) else {}
        boards.append(
            Pinboard(
                id=entry.get("id"),
                title=entry.get("title") or "",
                columns=columns,
                attachments=_parse_attachments(entry.get("staticFiles")),
                author=author.get("displayname") or "",
                students_can_create_tiles=bool(entry.get("studentsAndGuardiansCanCreateTiles")),
            )
        )
    return boards


def enabled_absence_types(settings):
    settings = settings or {}
    types = ["sick", "leave"]
    if settings.get("requestToSchools_studentAbsence_isActive") is False:
        types.remove("leave")
    deregister = deregister_options(settings)
    if deregister:
        types.append("deregister")
    if settings.get("requestToSchools_notAttend_afternoonCare_isActive"):
        types.append("daycare")
    return types


def deregister_options(settings):
    settings = settings or {}
    options = []
    if settings.get("requestToSchools_notAttend_bus_isActive"):
        options.append("bus")
    if settings.get("requestToSchools_notAttend_kindergarten_isActive"):
        options.append("kindergarten")
    if settings.get("requestToSchools_notAttend_lunch_isActive"):
        options.append("lunch")
    return options


def absence_rules(settings):
    settings = settings or {}
    pickup_times = settings.get("requestToSchools_notAttend_afternoonCare_pickupTimes")
    return {
        "sick_by_lesson": bool(settings.get("sickNotes_guardiansCanReportByLesson")),
        "sick_comment": bool(settings.get("sickNotes_allowTextnoteForGuardiansAndStudents")),
        "sick_cutoff": settings.get("sickNotes_latestTimeToReportASickNoteToday") or "",
        "sick_cutoff_message": settings.get("sickNotes_tooLateMessageForToday") or "",
        "duty_hint": settings.get("sickNotes_dutyToReportTooltip") or "",
        "leave_min_days": _int_setting(settings, "requestToSchools_studentAbsence_minDays"),
        "daycare_min_days": _int_setting(
            settings, "requestToSchools_notAttend_afternoonCare_minDays"
        ),
        "daycare_cutoff": settings.get("dayCare_latestTimeToCancelAttendanceToday") or "",
        "daycare_reason_required": bool(
            settings.get("requestToSchools_notAttend_afternoonCare_noteRequired")
        ),
        "daycare_custom_pickup": bool(
            settings.get("requestToSchools_notAttend_afternoonCare_allowCustomPickupTime")
        ),
        "daycare_pickup_times": list(pickup_times) if isinstance(pickup_times, list) else [],
    }


def _int_setting(settings, key):
    try:
        return int(settings.get(key) or 0)
    except (TypeError, ValueError):
        return 0


class SharedReads:
    def __init__(self, clock, seconds=SHARED_READ_SECONDS):
        self.clock = clock
        self.seconds = seconds
        self._lock = threading.Lock()
        self._entries = {}

    @staticmethod
    def key(path, params):
        return path, tuple(sorted((params or {}).items()))

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or self.clock() - entry[0] >= self.seconds:
                return None
            return copy.deepcopy(entry[1])

    def put(self, key, value):
        with self._lock:
            now = self.clock()
            self._entries = {kept: entry for kept, entry in self._entries.items() if now - entry[0] < self.seconds}
            self._entries[key] = (now, copy.deepcopy(value))

    def clear(self):
        with self._lock:
            self._entries.clear()


def answer_fingerprint(payload):
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def timetable_params(reference, course_ids, substitutions):
    params = {
        "date": query_date(reference),
        "week": "true",
        "substitutions": "true" if substitutions else "false",
    }
    selector = course_filter(course_ids)
    if selector:
        params["filterBy"] = selector
    return params


def refusal_key(path, params=None):
    return ("school-app", path.removeprefix(API_ROOT + "/"), query_key(params, PROJECTION_PARAMS))


def note_refusal(refusals, path, response, params=None):
    status = getattr(response, "status_code", 0)
    key = refusal_key(path, params)
    if status in GONE_STATUSES:
        refusals.note(key, status)
    else:
        refusals.forget(key)


class RefusedAnswer:
    def __init__(self, status_code):
        self.status_code = status_code

    def json(self):
        raise ValueError("refused earlier")


class DieSchulAppClient:
    refusals = None

    def __init__(
        self, base_url, session, timeout=30, on_expired=None, on_answered=None, shared=None, regular_plans=None,
        refusals=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout = timeout
        self.on_expired = on_expired
        self.on_answered = on_answered
        self.shared = shared
        self.regular_plans = regular_plans
        self.refusals = refusals
        self.last_status = 0

    def _refused_earlier(self, path, params=None):
        if self.refusals is None:
            return 0
        status = self.refusals.status_of(refusal_key(path, params))
        if status:
            self.last_status = status
        return status

    def _note_answer(self, path, response, params=None):
        if self.refusals is not None:
            note_refusal(self.refusals, path, response, params)

    def _checked(self, response):
        self.last_status = getattr(response, "status_code", 0)
        if self.last_status == EXPIRED_STATUS and callable(self.on_expired):
            self.on_expired()
        elif self.last_status == 200 and callable(self.on_answered):
            self.on_answered()
        return response

    def _require(self, path, params=None):
        data = self._get(path, params)
        if data is None and self.last_status == EXPIRED_STATUS:
            raise DataError("school app session expired", message_key=SCHOOL_APP_EXPIRED_KEY, detail={"path": path})
        if data is None:
            raise DataError(
                "school app did not answer with data",
                message_key=SCHOOL_APP_UNREADABLE_KEY,
                detail={"path": path},
            )
        return data

    def _get(self, path, params=None):
        if self.shared is None or path not in SHARED_READ_PATHS:
            return self._fetch(path, params)
        return self._kept(self.shared, path, params)

    def _kept(self, cache, path, params, key=None, timeout=None):
        key = key or SharedReads.key(path, params)
        cached = cache.get(key)
        if cached is not None:
            return cached
        data = self._fetch(path, params, timeout)
        if data is not None:
            cache.put(key, data)
        return data

    def _fetch(self, path, params=None, timeout=None):
        if self._refused_earlier(path, params):
            return None
        response = self._checked(
            self.session.get(f"{self.base_url}{API_ROOT}/{path}", params=params, timeout=timeout or self.timeout)
        )
        self._note_answer(path, response, params)
        if response.status_code == RATE_LIMIT_STATUS:
            raise rate_limit_outage(response)
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def students(self):
        return parse_students(self._get("students/"))

    def me_with_children(self):
        return self._get("users/me", {"fields": CHILDREN_FIELDS})

    def own_account(self):
        return self._require("users/me", {"fields": OWN_ACCOUNT_FIELDS})

    def current_timetable(self, reference, course_ids, substitutions=False):
        return self._get(CURRENT_TIMETABLE_PATH, timetable_params(reference, course_ids, substitutions))

    def regular_timetable(self, reference, course_ids, current=None):
        params = timetable_params(reference, course_ids, False)
        if self.regular_plans is None:
            return self._fetch(CURRENT_TIMETABLE_PATH, params, REGULAR_PLAN_TIMEOUT)
        key = SharedReads.key(CURRENT_TIMETABLE_PATH, params) + (answer_fingerprint(current),)
        return self._kept(self.regular_plans, CURRENT_TIMETABLE_PATH, params, key, REGULAR_PLAN_TIMEOUT)

    def school(self):
        return parse_school(self._get("schools/"))

    def school_settings(self):
        data = self._get("school-settings/")
        if isinstance(data, list):
            return data[0] if data else {}
        return data or {}

    def school_settings_or_raise(self):
        data = self._require("school-settings/")
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            raise DataError(
                "school app answered settings in an unknown shape",
                message_key=SCHOOL_APP_UNREADABLE_KEY,
                detail={"path": "school-settings/"},
            )
        return data

    def services(self):
        return self._get("services/") or []

    def period_times(self):
        return parse_period_times(self._get("timetable-slots/", {"filterBy": LESSON_FILTER}))

    def timetable_slots_or_raise(self):
        slots = self._require("timetable-slots/", {"filterBy": LESSON_FILTER})
        if not isinstance(slots, list):
            raise DataError(
                "school app answered slots in an unknown shape",
                message_key=SCHOOL_APP_UNREADABLE_KEY,
                detail={"path": "timetable-slots/"},
            )
        return slots

    def period_slots(self):
        return parse_period_slots(self._get("timetable-slots/", {"filterBy": LESSON_FILTER}))

    def lesson_slots(self):
        slots = self._get("timetable-slots/", {"filterBy": LESSON_FILTER}) or []
        result = []
        for slot in slots:
            number = slot.get("number")
            if number is None:
                continue
            result.append({"number": number, "name": slot.get("name") or ""})
        return result

    def send_request(self, request):
        url = f"{self.base_url}{API_ROOT}/{request.path}"
        if request.body_mode == BODY_JSON:
            return self._checked(self.session.post(url, json=request.payload, timeout=self.timeout))
        parts = [(name, (None, value)) for name, value in form_fields(request.payload).items()]
        for attachment in request.attachments:
            parts.append(
                (
                    ATTACHMENT_FIELD_NAME,
                    (
                        attachment.get("filename") or "attachment",
                        attachment.get("content") or b"",
                        attachment.get("content_type") or "application/octet-stream",
                    ),
                )
            )
        return self._checked(
            self.session.post(
                url,
                files=parts,
                headers=request.headers or None,
                timeout=self.timeout,
            )
        )

    def delete_entry(self, path):
        return self._checked(self.session.delete(f"{self.base_url}{API_ROOT}/{path}", timeout=self.timeout))

    def pinboards_or_raise(self):
        return parse_pinboards(self._require("pinboards/", PINBOARD_PARAMS))

    def _sick_note_selection(self):
        refused = self._refused_earlier(SICK_NOTE_SELECTION_PATH)
        if refused:
            return RefusedAnswer(refused)
        response = self._checked(
            self.session.get(f"{self.base_url}{API_ROOT}/{SICK_NOTE_SELECTION_PATH}", timeout=self.timeout)
        )
        self._note_answer(SICK_NOTE_SELECTION_PATH, response)
        if response.status_code == RATE_LIMIT_STATUS:
            raise rate_limit_outage(response)
        if response.status_code == EXPIRED_STATUS:
            raise DataError("school app session expired", message_key=SCHOOL_APP_EXPIRED_KEY)
        return response

    def sick_note_children_or_raise(self):
        response = self._sick_note_selection()
        if response.status_code in REFUSED_STATUSES:
            return []
        if response.status_code != 200:
            raise DataError(
                "school app did not answer with data",
                message_key=SCHOOL_APP_UNREADABLE_KEY,
                detail={"path": SICK_NOTE_SELECTION_PATH, "status": response.status_code},
            )
        try:
            return parse_students(response.json())
        except ValueError as error:
            raise DataError("school app answered no json", message_key=SCHOOL_APP_UNREADABLE_KEY) from error

    def pinboards(self):
        return parse_pinboards(self._get("pinboards/", PINBOARD_PARAMS))

    def sick_note_children_listed(self):
        response = self._sick_note_selection()
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        return parse_students(payload) if isinstance(payload, list) else None

    def sick_note_children(self):
        return parse_students(self._get(SICK_NOTE_SELECTION_PATH))

    def sick_notes(self, since=None):
        return self._get("sickNotes/", _sick_note_filter(since)) or []

    def sick_notes_or_raise(self, since=None):
        return self._require("sickNotes/", _sick_note_filter(since))

    def user_requests(self, path, student_id=None):
        return self._get(path, _request_filter(student_id)) or []

    def user_requests_or_raise(self, path, student_id=None):
        return self._require(path, _request_filter(student_id))
