import ipaddress
import json
import logging
import re
import socket
import time
from collections import namedtuple
from datetime import date
from urllib.parse import unquote, urldefrag, urljoin, urlparse, urlsplit

import requests
from bs4 import BeautifulSoup

from .. import requestlog
from ..lockout import LOCKED, classify_login_response, login_refusal
from .auth import apply_login_fields, fill_two_factor_code
from .pages import base_shape, refusal_of
from .query import query_key
from .children import (
    child_page_message_key,
    child_select_present,
    page_diagnosis,
    parse_children,
    time_table_absence,
    time_table_recognised,
    time_table_session_lost,
)
from .dsa import SCHOOL_APP_EXPIRED_KEY
from .errors import (
    LOGIN_SESSION_KEY,
    LOGIN_TWOFACTOR_KEY,
    DataError,
    LoginError,
    OutageError,
    PasswordError,
    PasswordUnclearError,
    RATE_LIMIT_STATUS,
    REASON_CONNECTION,
    REASON_TIMEOUT,
    REASON_BAD_CREDENTIALS,
    REASON_DEFAULT_PASSWORD,
    REASON_LOCKED,
    REASON_MAINTENANCE_PAGE,
    REASON_TWOFACTOR_SETUP,
    REASON_UNEXPECTED,
    REASON_UNKNOWN_ACCOUNT,
    TwoFactorError,
    rate_limit_outage,
    TwoFactorSetupRequired,
    status_reason,
    transport_outage,
)
from .forms import (
    find_client_redirect,
    find_login_form,
    find_two_factor_form,
    parse_forms,
)
from .timetable import (
    TIME_TABLE_REFUSED_STATUSES,
    TIME_TABLE_SOURCE,
    TIMETABLE_REFUSED_KEY,
    TIMETABLE_SHAPE_KEY,
    data_params,
    parse_time_table,
)
from .totp import generate_code
from .twofactor import (
    SETUP_STEP_ACTIVATE,
    SETUP_STEP_NAME,
    TOKEN_ID,
    build_confirm_payload,
    build_password_payload,
    build_setup_payload,
    extract_form_errors,
    parse_password_form,
    parse_registration,
    parse_setup_page,
    parse_delete_token,
    parse_token_list,
    parse_token_names,
    parse_token_rows,
    password_changed,
    recognised_token_list,
    registration_rejected,
    setup_required,
    setup_shape,
    token_listed,
)

logger = logging.getLogger(__name__)

LOGIN_FAILED_MARKER = "Anmeldung fehlgeschlagen"
LOGIN_RETRY_SECONDS = 3
PASSWORD_UNVERIFIED = "password change could not be verified"
SESSION_COOKIE = "IServSession"
SECURITY_PATH = "/iserv/account/settings/security"
TWOFACTOR_ADD_PATH = "/iserv/auth/settings/twofactor/add"
TWOFACTOR_LIST_PATH = "/iserv/auth/settings/twofactor/"
TWOFACTOR_DELETE_PATH = "/iserv/auth/settings/twofactor/delete/{uuid}"
TOKEN_LIST_UNCLEAR_KEY = "api.disconnect.unclear"
GONE_STATUS = 404
MAX_REDIRECTS = 6
TIME_TABLE_PAGE = "/iserv/time-table/"
TIME_TABLE_DATA = "/iserv/time-table/data"
KEPT_ANSWER_SECONDS = 120
SETUP_NO_FORM_KEY = "api.wizard.setup.noForm"
SETUP_LINK_LIMIT = 3
SETUP_LINK_SKIPS = ("delete", "remove", "logout")
SETUP_LINK_ROOT = "/iserv/"
SETUP_OK = "ok"
SETUP_REJECTED = "rejected"
SETUP_UNCERTAIN = "uncertain"
SetupOutcome = namedtuple("SetupOutcome", "status setup")


ACCEPTED_LOGIN_STATUSES = (200, 302)
REGISTRATION_UNCONFIRMED_KEY = "api.twofactor.unconfirmed"
LOGIN_CREDENTIALS_KEY = "api.login.credentials"
LOGIN_UNKNOWN_ACCOUNT_KEY = "api.login.unknownAccount"
LOGIN_DEFAULT_PASSWORD_KEY = "api.login.defaultPassword"
LOGIN_TWOFACTOR_SETUP_KEY = "api.login.twofactorSetup"
LOGIN_LOCKED_KEY = "api.login.locked"
REFUSAL_KEYS = {
    REASON_BAD_CREDENTIALS: LOGIN_CREDENTIALS_KEY,
    REASON_UNKNOWN_ACCOUNT: LOGIN_UNKNOWN_ACCOUNT_KEY,
    REASON_DEFAULT_PASSWORD: LOGIN_DEFAULT_PASSWORD_KEY,
    REASON_LOCKED: LOGIN_LOCKED_KEY,
}
MAINTENANCE_MARKERS = ("wartung", "maintenance")


def server_failure(response):
    status = int(getattr(response, "status_code", 0) or 0)
    if status == RATE_LIMIT_STATUS:
        return rate_limit_outage(response)
    if status >= 500:
        return OutageError(status_reason(status), detail=base_shape(response))
    return None


def login_form_of(response):
    failure = server_failure(response)
    if failure is not None:
        raise failure
    text = getattr(response, "text", "") or ""
    form = find_login_form(parse_forms(text, getattr(response, "url", "")))
    if form is not None:
        return form
    lowered = text.lower()
    reason = REASON_MAINTENANCE_PAGE if any(marker in lowered for marker in MAINTENANCE_MARKERS) else REASON_UNEXPECTED
    raise OutageError(reason, detail=base_shape(response))


def login_shape(response, stage, two_factor_offered):
    text = getattr(response, "text", "") or ""
    forms = parse_forms(text, getattr(response, "url", ""))
    shape = base_shape(response)
    shape.update({
        "login_stage": stage,
        "two_factor_offered": two_factor_offered,
        "two_factor_again": find_two_factor_form(forms) is not None,
        "login_form_again": find_login_form(forms) is not None,
    })
    wording = refusal_of(response)
    if wording:
        shape["refusal"] = wording
    return shape


def registration_shape(response, name):
    shape = base_shape(response)
    shape["token_listed"] = name in parse_token_names(getattr(response, "text", "") or "")
    shape["token_rows"] = len(parse_token_rows(getattr(response, "text", "") or ""))
    wording = refusal_of(response)
    if wording:
        shape["refusal"] = wording
    return shape


def password_outcome(answer, cookie_names):
    if int(getattr(answer, "status_code", 0) or 0) not in ACCEPTED_LOGIN_STATUSES:
        return None
    text = getattr(answer, "text", "") or ""
    if LOGIN_FAILED_MARKER in text or login_refusal(text):
        return False
    forms = parse_forms(text, getattr(answer, "url", ""))
    if find_two_factor_form(forms) is not None:
        return True
    if SESSION_COOKIE in (cookie_names or set()):
        return True
    return None


CappedBody = namedtuple("CappedBody", "status_code text truncated")
FileBody = namedtuple("FileBody", "status_code url headers content truncated")
TimeTablePage = namedtuple("TimeTablePage", "absent select children")
CAPPED_CHUNK = 64 * 1024
REDIRECT_NONE = "none"
REDIRECT_SAME_HOST = "same host"
REDIRECT_OTHER_HOST = "other host"


def host_kind(url, base_url):
    target = requestlog.url_host(url)
    return REDIRECT_SAME_HOST if target and target == requestlog.url_host(base_url) else REDIRECT_OTHER_HOST


def redirect_kind(url, status, location, base_url):
    if not 300 <= int(status or 0) < 400 or not location:
        return REDIRECT_NONE
    return host_kind(urljoin(str(url or ""), str(location)), base_url)


CHAIN_REFUSED = "target refused"
CHAIN_TOO_LONG = "too many redirects"
CHAIN_OUT_OF_TIME = "time budget reached"
CHAIN_ISERV_PAGE = "chain stopped at an IServ page"
CHAIN_ISERV_SIGN_IN = "chain stopped at the IServ sign-in page"
CHAIN_BLOCKED_PATH = "chain stopped before a write or sign-out path"
CHAIN_STEP_AGAIN = "chain stopped at a repeated IServ sign-in step"
HOP_WORD = re.compile(r"[^a-z]+")
ISERV_SIGN_IN_PATHS = ("/iserv/auth/auth",)
MODULE_SIGN_IN_STEP = re.compile(r"^/iserv/[a-z0-9-]{1,40}/auth$")
FRAME_HEADERS = ("X-Frame-Options", "Content-Security-Policy")
KEPT_HEADERS = FRAME_HEADERS + ("Retry-After",)
ISERV_LOGIN_PREFIX = "/iserv/auth/login"
CHAIN_BLOCKED_HOSTS = ("localhost",)
CHAIN_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home.arpa")
ChainHop = namedtuple("ChainHop", "status where")
RedirectChain = namedtuple("RedirectChain", "hops landing stop reader")


class UnfollowedAnswer:
    def __init__(self, status_code, url, content_type, text, truncated, redirect, next_url="", kept=None):
        self.status_code = status_code
        self.url = url
        self.headers = {"Content-Type": content_type} if content_type else {}
        self.headers.update(kept or {})
        self.text = text
        self.content = text.encode("utf-8")
        self.truncated = truncated
        self.redirect = redirect
        self.next_url = next_url

    def json(self):
        return json.loads(self.text)


def resolve_host(host):
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def _public_address(address):
    try:
        return ipaddress.ip_address(str(address).split("%", 1)[0]).is_global
    except ValueError:
        return False


def _plain_url(text):
    return bool(text) and "\\" not in text and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in text)


def _origin_of(parts):
    if parts.scheme.lower() != "https" or not parts.hostname or "@" in parts.netloc:
        return None
    return parts.hostname.lower(), parts.port or 443


def _https_origin(url):
    text = str(url or "")
    if not _plain_url(text):
        return None
    try:
        written = _origin_of(urlsplit(text))
        sent = _origin_of(urlsplit(requests.Request("GET", text).prepare().url))
    except (requests.RequestException, ValueError, UnicodeError):
        return None
    return written if written is not None and written == sent else None


def chain_target_allowed(url, resolver=resolve_host):
    origin = _https_origin(url)
    host = origin[0] if origin is not None else ""
    if "." not in host or host in CHAIN_BLOCKED_HOSTS or host.endswith(CHAIN_BLOCKED_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    try:
        addresses = list(resolver(host) or ())
    except (OSError, UnicodeError, ValueError):
        return False
    return bool(addresses) and all(_public_address(address) for address in addresses)


def module_sign_in_steps(steps):
    return tuple(step for step in steps or () if isinstance(step, str) and MODULE_SIGN_IN_STEP.match(step))


def iserv_sign_in_step(url, steps=()):
    text = str(url or "")
    try:
        path = urlsplit(text).path
        allowed = ISERV_SIGN_IN_PATHS + module_sign_in_steps(steps)
        return path in allowed and urlsplit(requests.Request("GET", text).prepare().url).path == path
    except (requests.RequestException, ValueError, UnicodeError):
        return False


def blocked_hop(url, words):
    if not words:
        return False
    try:
        path = unquote(urlsplit(str(url or "")).path).casefold()
    except ValueError:
        return True
    return any(word in words for part in path.split("/") for word in HOP_WORD.split(part) if word)


def iserv_stop(url):
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        path = ""
    return CHAIN_ISERV_SIGN_IN if path.startswith(ISERV_LOGIN_PREFIX) else CHAIN_ISERV_PAGE


class ChainSessions:
    def __init__(self, home_url, home, own, steps=()):
        self.home_origin = _https_origin(home_url)
        self.home = home
        self.own = own
        self.steps = module_sign_in_steps(steps)

    def at_home(self, url):
        origin = _https_origin(url)
        return origin is not None and origin == self.home_origin

    def session_for(self, url):
        return self.home if self.at_home(url) and iserv_sign_in_step(url, self.steps) else self.own

    def get(self, url, **kwargs):
        return self.session_for(url).get(url, **kwargs)


class ChainReader:
    def __init__(self, home_url, session, landing_url):
        self.home_url = home_url
        self.session = session
        parts = urlparse(landing_url)
        self.origin = "%s://%s" % (parts.scheme, parts.netloc)

    def fetch_unfollowed(self, path, limit, timeout, expired=None):
        return unfollowed_get(self.session, self.origin + path, limit, timeout, self.home_url, expired)

    def fetch_capped(self, path, limit, timeout, expired=None):
        return capped_get(self.session, self.origin + path, limit, timeout, expired)


def capped_get(session, url, limit, timeout, expired=None):
    response = session.get(url, timeout=timeout, stream=True, allow_redirects=False)
    try:
        text, truncated = _read_capped(response, limit, expired)
    finally:
        response.close()
    return CappedBody(int(response.status_code or 0), text, truncated)


def unfollowed_get(session, url, limit, timeout, home_url, expired=None, headers=None):
    extra = {"headers": dict(headers)} if headers else {}
    response = session.get(url, timeout=timeout, stream=True, allow_redirects=False, **extra)
    try:
        status = int(response.status_code or 0)
        location = response.headers.get("Location")
        redirect = redirect_kind(url, status, location, home_url)
        next_url = urldefrag(urljoin(url, location))[0] if redirect != REDIRECT_NONE else ""
        text, truncated = ("", False) if next_url else _read_capped(response, limit, expired)
    finally:
        response.close()
    kept = {name: str(response.headers.get(name)) for name in KEPT_HEADERS if response.headers.get(name)}
    return UnfollowedAnswer(status, url, str(response.headers.get("Content-Type") or ""), text, truncated, redirect, next_url, kept)


def _read_capped(response, limit, expired=None):
    body = bytearray()
    for chunk in response.iter_content(chunk_size=CAPPED_CHUNK):
        body.extend(chunk)
        if len(body) > limit:
            del body[limit:]
            return bytes(body).decode("utf-8", "replace"), True
        if expired is not None and expired():
            return bytes(body).decode("utf-8", "replace"), True
    return bytes(body).decode("utf-8", "replace"), False


class IServClient:
    def __init__(self, base_url, session=None, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.session = requestlog.install(session or requests.Session(), urlparse(self.base_url).hostname or "")
        self.session.headers.setdefault("User-Agent", "ranzenpost/2612.1.0")
        self.timeout = timeout
        self.username = ""
        self.login_page = ""
        self.landing_page = None
        self.refusal = ""
        self.answered = False
        self.sleeper = time.sleep
        self.clock = time.time
        self._kept = {}
        self.new_chain_session = requests.Session
        self.resolve_host = resolve_host

    def login(self, username, password, code_provider):
        self.username = username
        response = self._get("/iserv/")
        login_form = login_form_of(response)
        self.login_page = response.text

        payload = apply_login_fields(login_form.fields, username, password)
        response = self._post(login_form.action, payload)
        self._raise_server_failure(response)
        refusal = login_refusal(response.text)
        if not refusal and self._locked_out(response):
            refusal = REASON_LOCKED
        if refusal:
            raise LoginError(
                "iserv refused the sign-in: " + refusal,
                message_key=REFUSAL_KEYS[refusal],
                detail=login_shape(response, "credentials", False),
                reason=refusal,
            )

        two_factor_form = find_two_factor_form(parse_forms(response.text, response.url))
        offered = two_factor_form is not None
        if offered:
            code = code_provider()
            payload = fill_two_factor_code(two_factor_form.fields, code)
            if "_remember_me" in payload:
                payload["_remember_me"] = "on"
            response = self._post(two_factor_form.action, payload)
            self._raise_server_failure(response)

        response = self._follow_client_redirects(response)
        self.landing_page = response
        if not offered and setup_required(response.text, response.url, self.is_authenticated()):
            raise TwoFactorSetupRequired(
                "iserv requires setting up two-factor first",
                message_key=LOGIN_TWOFACTOR_SETUP_KEY,
                detail=login_shape(response, "twofactor_setup", False),
            )
        if not self.is_authenticated():
            again = find_two_factor_form(parse_forms(response.text, response.url)) is not None
            raise TwoFactorError(
                "session was not established",
                message_key=LOGIN_TWOFACTOR_KEY if offered and again else LOGIN_SESSION_KEY,
                detail=login_shape(response, "two_factor" if offered else "session", offered),
            )
        return self

    def _locked_out(self, response):
        if self.is_authenticated() or find_two_factor_form(parse_forms(response.text, response.url)) is not None:
            return False
        return classify_login_response(response.text) == LOCKED

    @staticmethod
    def _raise_server_failure(response):
        failure = server_failure(response)
        if failure is not None:
            raise failure

    def is_authenticated(self):
        return SESSION_COOKIE in self._cookie_names()

    def get_security_page(self):
        return self._get(SECURITY_PATH)

    def get_twofactor_add_page(self):
        return self._get(TWOFACTOR_ADD_PATH)

    def fetch(self, path, params=None, headers=None):
        if headers:
            return self._get_live(path, params=params, headers=dict(headers))
        return self._get(path, params=params)

    @staticmethod
    def _kept_key(path, params):
        return path, query_key(params)

    def fetch_live(self, path, params=None):
        return self._get_live(path, params=params)

    def fetch_and_keep(self, path, params=None):
        response = self._get_live(path, params=params)
        if int(getattr(response, "status_code", 0) or 0) == 200:
            now = self.clock()
            self._kept = {
                key: entry for key, entry in self._kept.items() if now - entry[0] < KEPT_ANSWER_SECONDS
            }
            self._kept[self._kept_key(path, params)] = (now, response)
        return response

    def forget_kept(self):
        self._kept = {}

    def _take_kept(self, path, kwargs):
        if not self._kept or set(kwargs) - {"params"}:
            return None
        entry = self._kept.pop(self._kept_key(path, kwargs.get("params")), None)
        if entry is None or self.clock() - entry[0] >= KEPT_ANSWER_SECONDS:
            return None
        return entry[1]

    def fetch_capped(self, path, limit, timeout, expired=None):
        try:
            return capped_get(self.session, self._url(path), limit, timeout, expired)
        except requests.RequestException as error:
            raise transport_outage(error) from error

    def fetch_file(self, path, limit, timeout=60):
        url = self._url(path)
        try:
            for _ in range(MAX_REDIRECTS):
                response = self.session.get(url, timeout=timeout, stream=True, allow_redirects=False)
                location = response.headers.get("location") if 300 <= int(response.status_code or 0) < 400 else ""
                if not location:
                    break
                response.close()
                url = urljoin(url, location)
                if not self._is_same_origin(url):
                    raise DataError("file redirected to another host")
            else:
                raise DataError("file redirected too often")
            try:
                body = bytearray()
                truncated = False
                for chunk in response.iter_content(chunk_size=CAPPED_CHUNK):
                    body.extend(chunk)
                    if len(body) > limit:
                        truncated = True
                        break
            finally:
                response.close()
        except requests.RequestException as error:
            raise transport_outage(error) from error
        return FileBody(int(response.status_code or 0), url, response.headers, bytes(body), truncated)

    def fetch_unfollowed(self, path, limit, timeout, expired=None, headers=None):
        try:
            return unfollowed_get(self.session, self._url(path), limit, timeout, self.base_url, expired, headers)
        except requests.RequestException as error:
            raise transport_outage(error) from error

    def continue_chain(self, answer, max_hops, limit, timeout, expired=None, home_steps=(), stop_words=frozenset()):
        hops = [ChainHop(int(answer.status_code or 0), host_kind(answer.url, self.base_url))]
        target = getattr(answer, "next_url", "")
        if getattr(answer, "redirect", REDIRECT_NONE) != REDIRECT_OTHER_HOST or not target:
            return RedirectChain(hops, None, CHAIN_REFUSED, None)
        own = requestlog.install(self.new_chain_session(), urlparse(self.base_url).hostname or "")
        own.headers["User-Agent"] = self.session.headers.get("User-Agent", "")
        chain = self.chain_sessions(own, home_steps)
        taken = set()
        for _ in range(max_hops):
            if expired is not None and expired():
                return RedirectChain(hops, None, CHAIN_OUT_OF_TIME, None)
            if not chain_target_allowed(target, self.resolve_host):
                return RedirectChain(hops, None, CHAIN_REFUSED, None)
            if chain.at_home(target) and not iserv_sign_in_step(target, chain.steps):
                return RedirectChain(hops, None, iserv_stop(target), None)
            if blocked_hop(target, stop_words):
                return RedirectChain(hops, None, CHAIN_BLOCKED_PATH, None)
            if chain.at_home(target) and urlsplit(target).path in chain.steps + ISERV_SIGN_IN_PATHS:
                if urlsplit(target).path in taken:
                    return RedirectChain(hops, None, CHAIN_STEP_AGAIN, None)
                taken.add(urlsplit(target).path)
            try:
                reply = unfollowed_get(chain, target, limit, timeout, self.base_url, expired)
            except requests.RequestException as error:
                return RedirectChain(hops, None, "error %s" % type(error).__name__, None)
            hops.append(ChainHop(reply.status_code, host_kind(target, self.base_url)))
            target = reply.next_url
            if not target:
                reader = None if chain.at_home(reply.url) else ChainReader(self.base_url, own, reply.url)
                return RedirectChain(hops, reply, "", reader)
        return RedirectChain(hops, None, CHAIN_TOO_LONG, None)

    def chain_sessions(self, own, steps=()):
        return ChainSessions(self.base_url, self.session, own, steps)

    def fetch_or_raise(self, path, params=None):
        response = self._get(path, params=params)
        self._raise_server_failure(response)
        if response.status_code != 200:
            raise DataError(f"request failed: {response.status_code}")
        return response

    def start_totp_registration(self):
        response = self.get_twofactor_add_page()
        registration = parse_registration(response.text, response.url)
        if registration is None:
            raise TwoFactorError("two-factor registration form not found")
        return registration

    def list_totp_tokens(self):
        return parse_token_names(self.fetch_or_raise(TWOFACTOR_LIST_PATH).text)

    def get_twofactor_list_page(self):
        return self._get(TWOFACTOR_LIST_PATH)

    def list_totp_token_rows(self):
        return parse_token_rows(self.fetch_or_raise(TWOFACTOR_LIST_PATH).text)

    def read_token_list(self):
        return parse_token_list(self.fetch_or_raise(TWOFACTOR_LIST_PATH).text)

    def delete_totp_token(self, uuid, code, csrf_token):
        if not isinstance(uuid, str) or not TOKEN_ID.fullmatch(uuid):
            raise DataError("two-factor token id refused")
        path = TWOFACTOR_DELETE_PATH.format(uuid=uuid)
        try:
            answer = self._delete(path, {"delete[code]": code, "delete[_token]": csrf_token})
        except OutageError as error:
            logger.warning("two-factor delete answer: none, the request failed on the way: %s", error.reason)
            answer = None
        status = int(getattr(answer, "status_code", 0) or 0)
        if answer is not None and status >= 400 and status != GONE_STATUS:
            raise DataError(f"two-factor delete failed: {status}")
        html, rows, _token = self.token_removal_list()
        return not token_listed(html, rows, uuid)

    def token_removal_list(self):
        try:
            response = self.fetch_or_raise(TWOFACTOR_LIST_PATH)
        except (DataError, requests.RequestException) as error:
            raise DataError("two-factor token list not read", message_key=TOKEN_LIST_UNCLEAR_KEY) from error
        html = getattr(response, "text", "") or ""
        rows = recognised_token_list(html)
        if rows is None:
            logger.warning("two-factor token list not recognised: %s", json.dumps(base_shape(response), sort_keys=True))
            raise DataError("two-factor token list not recognised", message_key=TOKEN_LIST_UNCLEAR_KEY)
        return html, rows, parse_delete_token(html)

    def _token_listing(self, name):
        try:
            response = self.fetch_or_raise(TWOFACTOR_LIST_PATH)
        except (DataError, requests.RequestException):
            return None, None
        text = getattr(response, "text", "") or ""
        url = getattr(response, "url", "") or ""
        if parse_setup_page(text, url) is not None or setup_required(text, url, True):
            return None, response
        return sum(1 for entry in parse_token_names(text) if entry == name), response

    def _listed_count(self, name):
        return self._token_listing(name)[0]

    @staticmethod
    def _listed_more(before, after):
        if before is None or after is None:
            return None
        return after > before

    def confirm_totp_registration(self, registration, name, verification_code, at=None):
        payload = build_confirm_payload(
            registration,
            name,
            verification_code,
            generate_code(registration.secret, at=at),
        )
        before = self._listed_count(name)
        result = self._post(registration.action, payload)
        if self._listed_more(before, self._listed_count(name)):
            return registration.secret
        errors = extract_form_errors(result.text)
        if errors or registration_rejected(result.text):
            raise TwoFactorError(errors[0] if errors else "two-factor registration was rejected")
        raise TwoFactorError(
            "two-factor registration could not be confirmed",
            message_key=REGISTRATION_UNCONFIRMED_KEY,
            detail=registration_shape(result, name),
        )

    def open_twofactor_setup(self, name, password):
        before, listed = self._token_listing(name)
        setup = self._read_setup(listed, "listed") if before is None else None
        page = listed
        if setup is None:
            page = self.landing_page
            setup = self._read_setup(page, "landing")
        if setup is None:
            for target in self._setup_targets(page):
                page = self._get(target)
                self._raise_server_failure(page)
                setup = self._read_setup(page, "linked")
                if setup is not None:
                    break
        if setup is not None and setup.step == SETUP_STEP_NAME:
            page = self._post(setup.action, build_setup_payload(setup, name, "", password))
            self._raise_server_failure(page)
            setup = self._read_setup(page, "named")
        if setup is None or setup.step != SETUP_STEP_ACTIVATE:
            raise TwoFactorError(
                "two-factor setup form not found",
                message_key=SETUP_NO_FORM_KEY,
                detail=dict(base_shape(page), setup=setup_shape(page)),
            )
        setup.listed_before = before
        return setup

    def _read_setup(self, response, where):
        if response is None:
            return None
        setup = parse_setup_page(getattr(response, "text", "") or "", getattr(response, "url", ""))
        if setup is not None and not self._is_same_origin(setup.action):
            setup = None
        shape = dict(base_shape(response), setup=setup_shape(response, setup), where=where)
        logger.info("two-factor setup page: %s", json.dumps(shape, sort_keys=True))
        return setup

    def _setup_targets(self, response):
        targets = []
        text = getattr(response, "text", "") or ""
        base = getattr(response, "url", "") or self.base_url
        for link in BeautifulSoup(text, "html.parser").find_all("a", href=True):
            target = urldefrag(urljoin(base, link["href"]))[0]
            path = urlsplit(target).path.lower()
            if not self._is_same_origin(target) or not path.startswith(SETUP_LINK_ROOT):
                continue
            if "twofactor" not in path.replace("-", ""):
                continue
            if any(word in path for word in SETUP_LINK_SKIPS) or target in targets:
                continue
            targets.append(target)
        add = self._url(TWOFACTOR_ADD_PATH)
        if add not in targets:
            targets.append(add)
        return targets[:SETUP_LINK_LIMIT]

    def confirm_twofactor_setup(self, setup, name, code, password):
        before = setup.listed_before
        try:
            answer = self._post(setup.action, build_setup_payload(setup, name, code, password))
        except OutageError:
            logger.warning("two-factor setup answer: none, the request failed on the way")
            return SetupOutcome(SETUP_UNCERTAIN, None)
        after = self._listed_count(name)
        status = int(getattr(answer, "status_code", 0) or 0)
        again = parse_setup_page(getattr(answer, "text", "") or "", getattr(answer, "url", ""))
        if again is not None and not self._is_same_origin(again.action):
            again = None
        shape = dict(base_shape(answer), setup=setup_shape(answer, again), listed_before=before, listed_after=after)
        logger.info("two-factor setup answer: %s", json.dumps(shape, sort_keys=True))
        if self._listed_more(before, after):
            return SetupOutcome(SETUP_OK, None)
        if after is not None and status < 500 and again is not None and again.step == SETUP_STEP_ACTIVATE:
            text = getattr(answer, "text", "") or ""
            if extract_form_errors(text) or registration_rejected(text):
                again.listed_before = before
                return SetupOutcome(SETUP_REJECTED, again)
        return SetupOutcome(SETUP_UNCERTAIN, None)

    def change_password(self, current, new):
        response = self.get_security_page()
        form = parse_password_form(response.text, response.url)
        if form is None:
            raise PasswordError("password change form not found")
        payload = build_password_payload(form, current, new)
        try:
            result = self._post(form.action, payload)
        except OutageError as error:
            if error.reason not in (REASON_TIMEOUT, REASON_CONNECTION):
                raise
            logger.warning("password change answer: none, the request failed on the way: %s", error.reason)
            raise PasswordUnclearError("the password change answer was lost") from error
        return self._verify_password_change(current, new, result.text)

    def _verify_password_change(self, current, new, html):
        accepts_new = self.accepts_password(new)
        if accepts_new is True:
            return True
        errors = extract_form_errors(html)
        rejection = errors[0] if errors else "password change was rejected"
        if accepts_new is False:
            raise PasswordError(rejection)
        self.sleeper(LOGIN_RETRY_SECONDS)
        if self.accepts_password(current) is True:
            raise PasswordError(rejection)
        if password_changed(html):
            return True
        raise PasswordError(PASSWORD_UNVERIFIED)

    def _probe_session(self):
        probe = requests.Session()
        probe.headers.update(self.session.headers)
        return probe

    def accepts_password(self, password):
        self.refusal = ""
        self.answered = False
        if not self.username or not password:
            return None
        probe = self._probe_session()
        try:
            page = probe.get(f"{self.base_url}/iserv/", timeout=self.timeout)
            form = find_login_form(parse_forms(page.text, page.url))
            if form is None:
                return None
            payload = apply_login_fields(form.fields, self.username, password)
            answer = probe.post(form.action, data=payload, timeout=self.timeout)
            for _ in range(MAX_REDIRECTS):
                if SESSION_COOKIE in {cookie.name for cookie in probe.cookies}:
                    break
                target = find_client_redirect(answer.text, answer.url)
                if not target:
                    break
                answer = probe.get(self._url(target), timeout=self.timeout)
            cookies = {cookie.name for cookie in probe.cookies}
            self.answered = server_failure(answer) is None
            self.refusal = login_refusal(answer.text) or ""
            code_prompt = find_two_factor_form(parse_forms(answer.text, answer.url)) is not None
            signed_in = SESSION_COOKIE in cookies
            if not self.refusal and not signed_in and not code_prompt and classify_login_response(answer.text) == LOCKED:
                self.refusal = LOCKED
            if not self.refusal and not code_prompt and setup_required(answer.text, answer.url, SESSION_COOKIE in cookies):
                self.refusal = REASON_TWOFACTOR_SETUP
            return password_outcome(answer, cookies)
        except requests.RequestException:
            return None
        finally:
            probe.close()

    def get_children(self):
        response = self._get("/iserv/time-table/")
        self._raise_server_failure(response)
        if response.status_code != 200 or not child_select_present(response.text):
            raise DataError(
                "child list page was not readable",
                message_key=child_page_message_key(response.status_code),
                detail=page_diagnosis(response),
            )
        return parse_children(response.text)

    def read_time_table_page(self):
        response = self._get(TIME_TABLE_PAGE)
        status = self._secondary_status(response)
        self._raise_session_lost(response)
        absent = time_table_absence(response)
        if absent:
            return TimeTablePage(absent, False, [])
        if status != 200:
            raise self._time_table_refusal("time-table page", response)
        text = getattr(response, "text", "") or ""
        if not time_table_recognised(text):
            raise DataError(
                "the time-table page was not recognised",
                message_key=TIMETABLE_SHAPE_KEY,
                detail=dict(page_diagnosis(response), source=TIME_TABLE_SOURCE, recognised=False),
            )
        return TimeTablePage("", child_select_present(text), parse_children(text))

    def read_time_table_week(self, child_id, reference=None):
        response = self._get(TIME_TABLE_DATA, params=data_params(child_id, reference or date.today()))
        status = self._secondary_status(response)
        self._raise_session_lost(response)
        if status in TIME_TABLE_REFUSED_STATUSES:
            raise DataError(
                f"time-table data answered {status}",
                message_key=TIMETABLE_REFUSED_KEY,
                detail=dict(page_diagnosis(response), source=TIME_TABLE_SOURCE),
            )
        if status != 200:
            raise self._time_table_refusal("time-table data", response)
        try:
            payload = response.json()
        except ValueError as error:
            raise DataError(
                "time-table data was not json",
                message_key=TIMETABLE_SHAPE_KEY,
                detail=dict(page_diagnosis(response), source=TIME_TABLE_SOURCE),
            ) from error
        week = parse_time_table(payload)
        week.answer = base_shape(response)
        return week

    @staticmethod
    def _secondary_status(response):
        status = int(getattr(response, "status_code", 0) or 0)
        if status == RATE_LIMIT_STATUS:
            raise rate_limit_outage(response)
        return status

    @staticmethod
    def _raise_session_lost(response):
        lost = time_table_session_lost(response)
        if lost:
            raise DataError(
                "the time-table module answered without a session",
                message_key=SCHOOL_APP_EXPIRED_KEY,
                detail=dict(base_shape(response), source=TIME_TABLE_SOURCE, session=lost),
            )

    @staticmethod
    def _time_table_refusal(what, response):
        status = int(getattr(response, "status_code", 0) or 0)
        return DataError(
            f"{what} answered {status}",
            message_key=TIMETABLE_SHAPE_KEY,
            detail=dict(page_diagnosis(response), source=TIME_TABLE_SOURCE),
        )

    def _cookie_names(self):
        return {cookie.name for cookie in self.session.cookies}

    def _follow_client_redirects(self, response):
        for _ in range(MAX_REDIRECTS):
            if self.is_authenticated():
                return response
            target = find_client_redirect(response.text, response.url)
            if not target:
                return response
            response = self._get(target)
        return response

    def _get(self, path, **kwargs):
        kept = self._take_kept(path, kwargs)
        if kept is not None:
            return kept
        return self._get_live(path, **kwargs)

    def _get_live(self, path, **kwargs):
        try:
            return self.session.get(self._url(path), timeout=self.timeout, **kwargs)
        except requests.RequestException as error:
            raise transport_outage(error) from error

    def _post(self, path, data):
        self.forget_kept()
        try:
            return self.session.post(self._url(path), data=data, timeout=self.timeout)
        except requests.RequestException as error:
            raise transport_outage(error) from error

    def _delete(self, path, data):
        self.forget_kept()
        try:
            return self.session.request("DELETE", self._url(path), data=data, timeout=self.timeout)
        except requests.RequestException as error:
            raise transport_outage(error) from error

    def _is_same_origin(self, url):
        target = urlparse(url)
        base = urlparse(self.base_url)
        return target.scheme == base.scheme and target.netloc == base.netloc

    def _url(self, path):
        if path.startswith("http"):
            if not self._is_same_origin(path):
                raise DataError("cross-origin request blocked")
            return path
        return f"{self.base_url}{path}"

    def post_form(self, url, data, files=None, headers=None, timeout=60):
        if not self._is_same_origin(url):
            raise DataError("cross-origin request blocked")
        self.forget_kept()
        extra = {"headers": headers} if headers else {}
        if files:
            extra["files"] = files
        return self.session.post(url, data=data, timeout=timeout, **extra)

    def send_json(self, method, url, payload=None, headers=None):
        if not self._is_same_origin(url):
            raise DataError("cross-origin request blocked")
        self.forget_kept()
        body = json.dumps(payload) if payload is not None else None
        return self.session.request(
            method, url, data=body, headers={"Content-Type": "application/json", **(headers or {})}, timeout=self.timeout
        )

    def post_absolute(self, url, data, timeout=30, follow_redirects=True, headers=None):
        if not self._is_same_origin(url):
            raise DataError("cross-origin request blocked")
        self.forget_kept()
        extra = {"headers": headers} if headers else {}
        return self.session.post(url, data=data, timeout=timeout, allow_redirects=follow_redirects, **extra)
