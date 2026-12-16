import logging
from datetime import timedelta

from . import courses, holidays, modules, period_grid
from .failure import failure_cause
from .identifiers import UNKNOWN_CHILD_KEY, as_int
from .iserv.dsa import SCHOOL_APP_UNREADABLE_KEY, TEACHER_ROLE_WORDS, parse_own_account
from .iserv.errors import DataError
from .iserv.timetable import display_rows
from .store import (
    OWN_CHILD_PREFIX,
    OWN_PROFILE_KEY,
    edit_config,
    is_own_key,
    is_own_profile,
    linked_children,
    names_own_profile,
    own_child_id,
)

logger = logging.getLogger(__name__)

OWN_PROFILE_REFUSED_KEY = "api.ownProfile.refused"
ACCOUNT_SECONDS = 600
EMPTY_REST_SECONDS = 6 * 3600
FAILED_REST_SECONDS = 3600
PROBED_WEEKS = (0, 1)


class AccountUnconfirmed(DataError):
    pass


def own_profile_refusal():
    return DataError("the account's own profile only has a timetable", message_key=OWN_PROFILE_REFUSED_KEY)


def drop_from_config(config):
    config["children"] = linked_children(config.get("children"))
    config[courses.FILTERS_KEY] = {
        child_id: value for child_id, value in courses.filters_of(config).items() if not child_id.startswith(OWN_CHILD_PREFIX)
    }
    config["poll_state"] = {key: value for key, value in (config.get("poll_state") or {}).items() if not is_own_key(key)}
    config["own_entries"] = [
        entry
        for entry in config.get("own_entries") or []
        if not (isinstance(entry, dict) and str(entry.get("child") or "").startswith(OWN_CHILD_PREFIX))
    ]
    period_grid.forget_profiles(config, OWN_CHILD_PREFIX)


class OwnProfile:
    def __init__(self, connection):
        self.connection = connection
        self._account = (0.0, None)
        self._rest_until = 0.0
        self._failures = 0
        self._without_courses = None

    def forget(self):
        self._account = (0.0, None)
        self._without_courses = None
        self.look_again()

    def look_again(self):
        self._rest_until = 0.0
        self._failures = 0

    def stored(self):
        listed = self.connection.store.load_config().get("children") or []
        return next((dict(child) for child in listed if is_own_profile(child)), None)

    def is_named_by(self, value):
        if names_own_profile(value):
            return True
        stored = self.stored()
        if stored is None:
            return False
        number = str(stored["child_id"])[len(OWN_CHILD_PREFIX):]
        return str(value or "").strip() == number or (as_int(value) is not None and as_int(value) == as_int(number))

    def listed(self):
        stored = self.stored()
        return [dict({"student_id": None, "class_full": "", "class_code": ""}, **stored)] if stored else []

    def child(self, child_id):
        stored = self.stored()
        if stored is None or str(stored.get("child_id") or "") != str(child_id):
            raise DataError("unknown child", message_key=UNKNOWN_CHILD_KEY)
        account = self._known_account()
        if own_child_id(account["account_id"]) != str(child_id):
            raise DataError("the school app answered for another account", message_key=SCHOOL_APP_UNREADABLE_KEY)
        return dict(self._refreshed(stored, account), course_ids=account["course_ids"])

    def _refreshed(self, stored, account):
        fresh = {field: account[field] for field in ("name", "class_name") if account[field] and account[field] != stored.get(field)}
        if not fresh:
            return stored

        def change(config):
            for child in config.get("children") or []:
                if is_own_profile(child) and child.get("child_id") == stored["child_id"]:
                    child.update(fresh)

        edit_config(self.connection.store, change)
        logger.info("school#%s own profile refreshed from the account: %s", self.connection.id, ", ".join(sorted(fresh)))
        return dict(stored, **fresh)

    def _known_account(self):
        stamp, known = self._account
        now = self.connection.clock()
        if known is not None and now - stamp <= ACCOUNT_SECONDS:
            return known
        if known is None and self._without_courses is not None and now - self._without_courses < ACCOUNT_SECONDS:
            raise self._unconfirmed()
        try:
            account = self._confirmed(self._read_account(), known, now)
        except Exception as error:
            if known is None:
                raise
            logger.info("school#%s own account not read again: %s", self.connection.id, type(error).__name__)
            account = known
        self._account = (now, account)
        return account

    @staticmethod
    def _unconfirmed():
        return AccountUnconfirmed("the account lists no courses, waiting for a second answer", message_key=SCHOOL_APP_UNREADABLE_KEY)

    def _confirmed(self, account, known, now):
        if account["course_ids"]:
            self._without_courses = None
        elif self._without_courses is None:
            self._without_courses = now
            raise self._unconfirmed()
        return account

    def _read_account(self):
        account = parse_own_account(self.connection._dsa().own_account())
        if account is None:
            raise DataError("the school app did not name the account", message_key=SCHOOL_APP_UNREADABLE_KEY)
        return account

    def find(self):
        if self.connection.clock() < self._rest_until or not self.connection.module_available(modules.TIMETABLE):
            return None
        try:
            account = self._read_account()
            found = self._offers_a_timetable(account)
        except Exception as error:
            pause = max(min(FAILED_REST_SECONDS * 2 ** self._failures, EMPTY_REST_SECONDS), int(getattr(error, "retry_after", None) or 0))
            self._failures += 1
            logger.info(
                "school#%s own timetable of the account not read, next try in %d min: %s",
                self.connection.id, pause // 60, failure_cause(error),
            )
            self._rest(pause)
            return None
        self._failures = 0
        if not found:
            logger.info("school#%s no linked child and no own timetable for this account", self.connection.id)
            self._rest(EMPTY_REST_SECONDS)
            return None
        self._account = (self.connection.clock(), account)
        entry = {"child_id": own_child_id(account["account_id"]), OWN_PROFILE_KEY: True, "name": account["name"] or self._username()}
        if account["class_name"]:
            entry["class_name"] = account["class_name"]
        return entry

    def _rest(self, seconds):
        self._rest_until = self.connection.clock() + seconds

    def _username(self):
        return str(self.connection.store.load_secrets().get("username") or "")

    def _offers_a_timetable(self, account):
        if not account["roles"] or any(word in role for role in account["roles"] for word in TEACHER_ROLE_WORDS):
            return False
        if account["has_children"] or not account["course_ids"] or self.connection.school_app_timetable_withheld():
            return False
        today = holidays.berlin_today()
        return any(
            display_rows(self.connection._school_timetable(today + timedelta(days=7 * offset), account["course_ids"]))
            for offset in PROBED_WEEKS
        )
