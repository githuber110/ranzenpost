from urllib.parse import urlsplit

from tests.school_profiles import BASE_MENU, ProfileSchool
from tests.time_table_school import (
    ABSENT,
    DSA_ROOT,
    SCHOOL_APP_REGULAR,
    SCHOOL_APP_SUBSTITUTED,
    VACATIONS,
    Answer,
    school_app_plan,
)

ACCOUNT_ID = 640001
OWN_ID = "own:640001"
OWN_NAME = "Noa Beispiel"
OWN_COURSE = {"id": 7001, "name": "06B", "type": "class"}
LINKED_CHILD = {
    "id": 500001,
    "forename": "Kim",
    "surname": "Muster",
    "displayname": "Muster Kim",
    "mainCourse": {"id": 7001, "name": "Klasse 5A", "externalId": "klasse.5a"},
    "courses": [{"id": 7001, "name": "Klasse 5A", "type": "class"}],
}
ACCOUNT_AS_STUDENT = {"id": ACCOUNT_ID, "displayname": OWN_NAME, "mainCourse": {"id": 7001, "name": "06B"}}
PARALLEL_WEEK = SCHOOL_APP_REGULAR + (
    (93001, 3, 2, "PHY", "ALT", "R302", 82007),
    (93002, 4, 1, "REL", "SON", "R115", 82008),
)
USERS_ME = DSA_ROOT + "users/me"
CURRENT_TIMETABLE = DSA_ROOT + "current-timetable/"
SELECTION = DSA_ROOT + "sickNotes/userSelection/"


class OwnAccountSchool(ProfileSchool):
    def __init__(self, week=(SCHOOL_APP_REGULAR, SCHOOL_APP_SUBSTITUTED), courses=(OWN_COURSE,), menu=BASE_MENU + ("dsa-timetable/timetable",), **fields):
        super().__init__(menu=menu, children_listed=False, slots=True, time_table=ABSENT, school_week=week, vacations=VACATIONS, **fields)
        self.courses = list(courses)
        self.linked = []
        self.selection = []
        self.account_status = 200
        self.plan_status = 200
        self.selection_status = 200
        self.roles = ["student"]
        self.display_name = OWN_NAME
        self.class_name = "06B"
        self.down = False
        self.posts = []

    def own_reads(self):
        return [params for params in self.paths(USERS_ME) if "courses.id" in str(params.get("fields") or "").split(",")]

    def plan_reads(self):
        return [params for params in self.paths(CURRENT_TIMETABLE) if params.get("filterBy")]

    def link(self, child=LINKED_CHILD):
        self.linked = [child]

    def _me(self):
        account = {
            "id": ACCOUNT_ID,
            "displayname": self.display_name,
            "forename": "Noa",
            "surname": "Beispiel",
            "roles": list(self.roles),
            "mainCourse": {"id": 7001, "name": self.class_name},
            "courses": list(self.courses),
        }
        if self.linked:
            account["children"] = list(self.linked)
        return account

    def _school_app(self, url, rest, params=None):
        fields = str((params or {}).get("fields") or "").split(",")
        if rest.startswith("users/me") and "courses.id" in fields and self.account_status != 200:
            return Answer(url, self.account_status, "")
        if rest.startswith("sickNotes/userSelection"):
            if self.selection_status != 200:
                return Answer(url, self.selection_status, "")
            return Answer(url, payload=list(self.selection), content_type="application/json")
        if rest.startswith("current-timetable"):
            if self.plan_status != 200:
                return Answer(url, self.plan_status, "")
            regular, current = self.school_week
            entries = regular if (params or {}).get("substitutions") == "false" else current
            payload = {"entries": school_app_plan(entries), "vacations": list(self.vacations), "schoolEvents": []}
            return Answer(url, payload=payload, content_type="application/json")
        return super()._school_app(url, rest, params)

    def get(self, url, params=None, timeout=None, **kwargs):
        if self.down:
            self.calls.append((urlsplit(url).path, dict(params or {})))
            return Answer(url, 503, "")
        return super().get(url, params=params, timeout=timeout, **kwargs)

    def post(self, url, data=None, timeout=None, **kwargs):
        self.posts.append(urlsplit(url).path)
        return super().post(url, data=data, timeout=timeout, **kwargs)

    def delete(self, url, timeout=None, **kwargs):
        self.posts.append(urlsplit(url).path)
        return Answer(url, 204, "")
