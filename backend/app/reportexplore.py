import re
from collections import namedtuple
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from . import valueshape
from .module_catalogue import slug_of
from .pageshape import code_text, label_shape, visible_text
from .pathpattern import path_only, placeholders
from .scriptscan import EXPR
from .vocabulary import FORM_LIST_LABELS, FORM_STATUS_WORDS, known_header_word

ROOT = "/iserv/"
META_REFRESH_TARGET = re.compile(r"url\s*=\s*['\"]?([^'\";\s]+)", re.IGNORECASE)
SCRIPT_REDIRECT = re.compile(
    r"""location(?:\.href)?\s*=\s*['"]([^'"]+)['"]|location\.(?:replace|assign)\(\s*['"]([^'"]+)['"]"""
)
ModuleRule = namedtuple(
    "ModuleRule",
    "routes details depth free_after first_free never max_ids forms scripts apis join rows media frames widgets lists cards",
    defaults=(frozenset(), False, 1, frozenset(), False, frozenset(), None, frozenset(), 0) + (False,) * 8,
)


def _words(text):
    return frozenset(str(text).split())


DETAIL_ROUTES = "show view detail details overview index list"
RULES = {
    "file": ModuleRule(
        routes=_words("- groups files folder cloud index"), depth=2, free_after=_words("groups"),
        never=_words("download zip unzip preview thumbnail export share"), max_ids=1,
    ),
    "addressbook": ModuleRule(
        routes=_words(DETAIL_ROUTES + " public private personal contact contacts add edit mailinglist"), details=True, depth=2,
        never=_words("export download vcard import"), max_ids=1, forms=_words("edit"),
    ),
    "todo": ModuleRule(routes=_words("home lists tasks api"), scripts=16, apis=True),
    "course-selection": ModuleRule(
        routes=_words(DETAIL_ROUTES + " choice choices selection selections election elections result results course courses"),
        details=True, depth=2, never=_words("export download"), max_ids=1, scripts=16, apis=True,
    ),
    "forum": ModuleRule(
        routes=_words("unread settings group overview index forum forums list"), depth=2, free_after=_words("group"),
        never=_words("topic topics thread threads post posts reply replies answer last read markread"), max_ids=1,
    ),
    "poll": ModuleRule(
        routes=_words(DETAIL_ROUTES + " participate participation result results"), details=True, depth=2,
        never=_words("vote export download"), max_ids=1, scripts=16, apis=True,
    ),
    "poll-quick": ModuleRule(
        routes=_words(DETAIL_ROUTES + " participate participation result results"), details=True, depth=2,
        never=_words("vote export download"), max_ids=1, scripts=16, apis=True,
    ),
    "etherpad": ModuleRule(
        routes=_words("show view pad pads add index list"), details=True, first_free=True,
        never=_words("export download timeslider import"), max_ids=1,
    ),
    "excalidraw": ModuleRule(
        routes=_words("show view board boards api add index list"), details=True, first_free=True,
        never=_words("export download"), max_ids=1, scripts=16, apis=True,
    ),
    "mailinglist": ModuleRule(
        routes=_words(DETAIL_ROUTES + " add edit import"), details=True, depth=2, first_free=True,
        never=_words("export download"), max_ids=1, forms=_words("edit"),
    ),
    "print": ModuleRule(
        routes=_words(DETAIL_ROUTES + " job jobs history credit credits redeem printer printers queue"), details=True, depth=2,
        never=_words("download cancel pdf"), max_ids=1, scripts=16, apis=True,
    ),
    "videoconference": ModuleRule(
        routes=_words("room rooms overview index list"), never=_words("join start enter guest invite end leave meeting create bbb"),
        scripts=16, apis=True, join=True, rows=True,
    ),
    "infodisplay": ModuleRule(routes=_words("show view display fullscreen"), details=True, media=True, widgets=True),
    "methodenguide": ModuleRule(media=True, frames=True),
    "althaus-fm": ModuleRule(
        never=_words("participate participation fill start add new create answer answers submit send delete edit export download print pdf show view detail details"),
        lists=True, cards=True,
    ),
}
COUNTER = re.compile(r"\s*\(?\d{1,4}\)?$")
LIST_PATHS = frozenset({"request", "requests"})
LIST_WORD = re.compile(r"^[a-z]{2,24}(?:-[a-z]{2,24}){0,2}$")
APP_API_WORDS = _words(
    "lists list tasks todos boards rooms polls jobs printers credit balance slides screens displays contacts choices "
    "selections elections courses items entries tags folders settings overview"
)
FRAME_TAGS = ("iframe", "frame")
ID_LIKE = re.compile(r"^(?=[^/]*\d)[A-Za-z0-9_.~$-]{4,64}$")
WORD_SPLIT = re.compile(r"[^a-z]+")
APP_ROOT_IDS = ("app", "root", "application")
APP_ROOT_ENDINGS = ("-app", "_app", "-root")
APP_ROOT_MARKS = ("data-v-app", "data-reactroot")
JOIN_MARKS = ("join", "bigbluebutton", "/bbb")
JOIN_ATTRIBUTES = ("href", "data-href", "data-url", "data-join-url", "data-link", "action", "formaction")
MAX_JOIN_SHAPES = 6
MAX_ROW_TABLES = 3
MAX_ROW_TEXTS = 10
ROW_TEXT_CHARS = 80
SOURCE_TAGS = ("iframe", "frame", "object", "embed", "img", "video", "audio", "source")
MAX_SOURCES = 20
FRAME_SOURCES = ("'self'", "'none'", "*", "https:")
FRAME_OPTIONS = ("DENY", "SAMEORIGIN", "ALLOW-FROM")
NOTICE_CLASSES = frozenset({"alert", "card", "panel", "widget", "notice", "callout", "well", "box", "jumbotron", "toast"})
NOTICE_ROLES = ("alert", "status")
NAVIGATION_MARK = re.compile(r"nav|sidebar|menu", re.IGNORECASE)
HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
HEADING_CLASSES = ("panel-heading", "panel-title", "card-header", "card-title", "alert-heading")
MAX_NOTICE_BLOCKS = 20
MAX_NOTICE_LINKS = 8


def as_prefixes(prefix):
    return tuple(prefix) if isinstance(prefix, (tuple, list)) else (prefix,)


def prefix_rest(path, prefix):
    for candidate in sorted(as_prefixes(prefix), key=len, reverse=True):
        if path.startswith(candidate):
            return path[len(candidate):]
    return None


def first_segment(prefix, root=ROOT):
    text = str(prefix or "")
    if not text.startswith(root):
        return ""
    return text[len(root):].split("/", 1)[0].strip().lower()


def rule_for(prefix, root=ROOT):
    for candidate in as_prefixes(prefix):
        segment = first_segment(candidate, root)
        rule = RULES.get(slug_of(segment) or segment)
        if rule is not None:
            return rule
    return None


def part_words(part):
    return frozenset(word for word in WORD_SPLIT.split(unquote(part).casefold()) if word)


def never_hit(rule, part):
    return rule is not None and bool(part_words(part) & rule.never)


def free_part(rule, previous, position, part):
    if rule is None:
        return False
    decoded = unquote(part)
    if "/" in decoded or "\\" in decoded or decoded.strip() in (".", "..") or any(word in decoded.casefold() for word in rule.never):
        return False
    if previous in rule.free_after:
        return True
    return position == 0 and rule.first_free and bool(ID_LIKE.match(decoded))


def list_beside(path, page_path, prefix, rule, text=""):
    base = str(page_path or "").rstrip("/") + "/"
    if rule is None or prefix_rest(base, prefix) is None or not path.startswith(base):
        return False
    name = path[len(base):].rstrip("/")
    if not LIST_WORD.match(name) or never_hit(rule, name):
        return False
    return name in LIST_PATHS or COUNTER.sub("", " ".join(str(text).split())).casefold().translate(UMLAUTS) in FORM_LIST_LABELS


def closed_page(path, prefix):
    rule = rule_for(prefix)
    return rule is not None and rule.lists and ("?" in path or not entry_page(path, prefix, rule))


def closed_script(path):
    return "/static/" not in path or "?" in path or not path.casefold().endswith(".js")


WORDED_TAGS = ("title", "label", "legend", "button", "option")
NAMING_ATTRIBUTES = ("id", "name", "for", "form", "class")
KEPT_PARENTS = ("script", "style")


def without_wording(html):
    soup = BeautifulSoup(html or "", "html.parser")
    for text in soup.find_all(string=True):
        if text.parent.name not in KEPT_PARENTS and text.find_parent("thead") is None:
            text.replace_with("")
    for node in soup.find_all(True):
        if node.name in WORDED_TAGS:
            node.clear()
        if node.name in ("option", "input", "button"):
            del node["value"]
        for name in NAMING_ATTRIBUTES:
            value = node.get(name)
            if isinstance(value, list):
                node[name] = [DIGITS.sub("n", part) for part in value]
            elif value:
                node[name] = DIGITS.sub("n", str(value))
    return str(soup)


class WordlessAnswer:
    def __init__(self, answer):
        self._answer = answer
        self.text = without_wording(getattr(answer, "text", "") or "")

    def __getattr__(self, name):
        return getattr(self._answer, name)


def entry_page(path, prefix, rule):
    rest = prefix_rest(path.rstrip("/") + "/", prefix)
    if rest is None:
        return False
    parts = [part for part in rest.split("/") if part]
    return len(parts) <= 1 and all(LIST_WORD.match(part) and not never_hit(rule, part) for part in parts)


def free_shape(path, prefix, rule):
    rest = prefix_rest(path, prefix)
    if rule is None or rest is None:
        return None
    shaped = []
    previous = ""
    for position, part in enumerate(part for part in rest.split("/") if part):
        shaped.append("<id>" if free_part(rule, previous, position, part) else part)
        previous = part.casefold()
    return path[:len(path) - len(rest)] + "/".join(shaped)


def _same_host_path(target, page_url, root=ROOT):
    page = urlsplit(page_url or "")
    parts = urlsplit(urljoin(page_url or "", str(target or "").strip()))
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != page.netloc.lower() or not parts.path.startswith(root):
        return ""
    return parts.path


def alias_prefixes(primary, html, page_url, root=ROOT):
    segment = first_segment(primary, root)
    own = slug_of(segment)
    found = [primary]
    if not own:
        return tuple(found)
    for tag in BeautifulSoup(html or "", "html.parser").find_all(("a", "form")):
        path = _same_host_path(tag.get("href") if tag.name == "a" else tag.get("action"), page_url, root)
        other = first_segment(path, root)
        if other and other != segment and slug_of(other) == own:
            candidate = root + other + "/"
            if candidate not in found:
                found.append(candidate)
    return tuple(found)


def app_bases(html, page_url, prefix, root=ROOT):
    bases = []
    tag = BeautifulSoup(html or "", "html.parser").find("base", href=True)
    path = _same_host_path(tag.get("href"), page_url, root) if tag is not None else ""
    if path:
        bases.append(path if path.endswith("/") else path + "/")
    for candidate in as_prefixes(prefix):
        if candidate not in bases:
            bases.append(candidate)
    return bases, bool(path)


def resolved_paths(pattern, bases, root=ROOT):
    text = str(pattern or "")
    relative = text.startswith(EXPR)
    if relative:
        text = text[len(EXPR):]
    if "<" in text or "?" in text or not text.startswith("/"):
        return []
    if text.startswith(root):
        return [text]
    if not relative and not text.startswith("/api/"):
        return []
    return [base.rstrip("/") + text for base in bases]


def app_root_line(html):
    for node in BeautifulSoup(html or "", "html.parser").find_all(True):
        ident = str(node.get("id") or "").strip()
        lowered = ident.casefold()
        marked = any(node.has_attr(mark) for mark in APP_ROOT_MARKS)
        if marked or lowered in APP_ROOT_IDS or (ident and lowered.endswith(APP_ROOT_ENDINGS)):
            label = node.name + ("#" + code_text(placeholders(ident)) if ident else "")
            return "- App root: %s, children %d" % (label, len(node.find_all(True, recursive=False)))
    return ""


def _join_target(node):
    for name in JOIN_ATTRIBUTES:
        value = str(node.get(name) or "").strip()
        if value and any(mark in value.casefold() for mark in JOIN_MARKS):
            return value
    return ""


def join_lines(html, page_url, link_shape):
    page = urlsplit(page_url or "")
    same = []
    other = 0
    for node in BeautifulSoup(html or "", "html.parser").find_all(True):
        value = _join_target(node)
        if not value:
            continue
        target = urlsplit(urljoin(page_url or "", value))
        if target.netloc.lower() != page.netloc.lower():
            other += 1
            continue
        same.append(link_shape(target.path))
    total = len(same) + other
    if not total:
        return ["- Join targets: none in the page"]
    shapes = []
    for shape in same:
        if shape not in shapes:
            shapes.append(shape)
    shown = " | ".join(shapes[:MAX_JOIN_SHAPES]) or "-"
    return ["- Join targets: %d, same host %d (%s), other host %d, never opened" % (total, len(same), shown, other)]


def _cell_text(cell):
    return visible_text(" ".join(cell.get_text(" ").split()), known_header_word)[:ROW_TEXT_CHARS]


def row_text_lines(html):
    lines = []
    for number, table in enumerate(BeautifulSoup(html or "", "html.parser").find_all("table")[:MAX_ROW_TABLES], 1):
        rows = []
        for row in table.find_all("tr")[:MAX_ROW_TEXTS]:
            cells = [_cell_text(cell) for cell in row.find_all(("td", "th"), recursive=False)]
            rows.append(" / ".join(cell or "-" for cell in cells) or "-")
        if rows:
            lines.append("- Table %d row texts: %s" % (number, " ; ".join(rows)))
    return lines


GRID_CLASS = "grid-stack"
GRID_ITEM_CLASS = "grid-stack-item"
WIDGET_MARK = "widget"
WIDGET_TAGS = ("iframe", "frame", "object", "embed", "img", "video", "canvas", "table", "svg")
WIDGET_LINK_ATTRIBUTES = ("src", "data", "href")
MAX_WIDGETS = 12
MAX_WIDGET_SOURCES = 4
MAX_WIDGET_KEYS = 8
WIDGET_CLASS_WORDS = frozenset(
    "infodisplay grid stack item content widget ext external html pdf file local clock gallery picture image calendar news text frame iframe".split()
)
CLASS_PART = re.compile(r"([-_])")
FRAME_LIKE_TAGS = ("iframe", "frame", "object", "embed")
KNOWN_SERVICES = (
    "webuntis.com", "untis.at", "untis.de", "dsbmobile.de", "heinekingmedia.de", "stundenplan24.de", "iserv.de",
    "google.com", "office.com", "office365.com", "sharepoint.com", "microsoft.com", "youtube.com", "padlet.com",
)
MAX_WIDGET_HEADERS = 8
WIDGET_PATH_WORDS = frozenset("iserv infodisplay public file files groups plan show raw pdf picture dieschulapp app-iserv -".split())


def widget_path_shape(value):
    parts = []
    for part in path_only(value).split("/"):
        if not part or part.casefold() in WIDGET_PATH_WORDS:
            parts.append(part)
        elif part.isdigit():
            parts.append("<n>")
        else:
            extension = valueshape.FILE_SEGMENT.match(part.lower())
            parts.append("<file>." + extension.group(1) if extension and extension.group(1) in valueshape.FILE_EXTENSIONS else "<seg>")
    return "/".join(parts)


def _classes(node):
    value = node.get("class") or []
    return value if isinstance(value, list) else str(value).split()


def _class_part(part):
    if part in ("-", "_", ""):
        return part
    if part.isdigit():
        return "<n>"
    return part if part.casefold() in WIDGET_CLASS_WORDS else "<word>"


def _widget_class(name):
    return "".join(_class_part(part) for part in CLASS_PART.split(name))


def _split(value, page_url=""):
    try:
        return urlsplit(urljoin(page_url or "", value))
    except ValueError:
        return None


def _widget_classes(item):
    found = []
    for node in [item] + item.find_all(True):
        for name in _classes(node):
            shown = _widget_class(name)
            if WIDGET_MARK in name.casefold() and shown not in found:
                found.append(shown)
    return found


def _value_kind(value, link_shape, page_url=""):
    text = str(value or "").strip()
    if text.startswith("/") or text.startswith(("http://", "https://")):
        target = _split(text, page_url)
        if target is None:
            return "unreadable link"
        if target.netloc and target.netloc.lower() != _host(page_url):
            return _other_host(target) + valueshape.link_shape(target.path)
        return widget_path_shape(target.path)
    if text.isdigit():
        return "number"
    return "text %d" % len(text)


def widget_other_host(target):
    return _other_host(target)


def _other_host(target):
    host = (target.hostname or "").lower()
    for service in KNOWN_SERVICES:
        if host == service or host.endswith("." + service):
            return "<other host: %s>" % service
    return "<other host>"


def _host(page_url):
    target = _split(page_url or "")
    return target.netloc.lower() if target is not None else ""


def _widget_keys(item, link_shape, page_url=""):
    keys = []
    for node in [item] + item.find_all(True):
        for name, value in node.attrs.items():
            if not name.startswith("data-") or name.startswith("data-gs-"):
                continue
            entry = "%s(%s)" % (code_text(placeholders(name)), _value_kind(value, link_shape, page_url))
            if entry not in keys:
                keys.append(entry)
    return keys


def _widget_sources(item, page_url, link_shape):
    host = _host(page_url)
    shown = []
    for node in item.find_all(WIDGET_TAGS + ("a",)):
        for attribute in WIDGET_LINK_ATTRIBUTES:
            value = str(node.get(attribute) or "").strip()
            if not value or value.startswith(("data:", "blob:", "javascript:", "#")):
                continue
            target = _split(value, page_url)
            if target is None:
                entry = "%s unreadable link" % node.name
            elif target.netloc and target.netloc.lower() != host:
                entry = "%s %s%s" % (node.name, _other_host(target), valueshape.link_shape(target.path))
            else:
                entry = "%s %s" % (node.name, widget_path_shape(target.path))
            if entry not in shown:
                shown.append(entry)
    return shown


def _widget_line(number, item, page_url, link_shape):
    tags = []
    for name in WIDGET_TAGS:
        count = len(item.find_all(name))
        if count:
            tags.append("%s %d" % (name, count))
    text = " ".join(item.get_text(" ").split())
    headers = []
    for cell in item.find_all("th"):
        shown = visible_text(" ".join(cell.get_text(" ").split()), known_header_word)[:24]
        if shown and shown not in headers:
            headers.append(shown)
    parts = [
        "classes " + (" ".join(_widget_classes(item)) or "-"),
        "tags " + (", ".join(tags) or "-"),
        "sources " + (" | ".join(_widget_sources(item, page_url, link_shape)[:MAX_WIDGET_SOURCES]) or "-"),
        "data " + (", ".join(_widget_keys(item, link_shape, page_url)[:MAX_WIDGET_KEYS]) or "-"),
        "table headers " + (" | ".join(headers[:MAX_WIDGET_HEADERS]) or "-"),
        "text %d chars" % len(text),
    ]
    return "- Widget %d: %s" % (number, "; ".join(parts))


def widget_host(page_url):
    return _host(page_url)


def widget_target(value, page_url):
    return _split(str(value or "").strip(), page_url) if str(value or "").strip() else None


def _widget_values(item):
    for node in [item] + item.find_all(True):
        if node.name in FRAME_LIKE_TAGS:
            yield node.get("src") or node.get("data")
        elif node.name == "img":
            yield node.get("src")
        for name, value in node.attrs.items():
            if name.startswith("data-") and not name.startswith("data-gs-") and isinstance(value, str) and value.strip().startswith(("/", "http://", "https://")):
                yield value


def widget_frame_paths(html, page_url):
    soup = BeautifulSoup(html or "", "html.parser")
    targets = []
    seen = set()
    for item in [node for node in soup.find_all(True) if GRID_ITEM_CLASS in _classes(node)]:
        for value in _widget_values(item):
            target = widget_target(value, page_url)
            if target is None or target.scheme not in ("http", "https"):
                continue
            key = (target.netloc.lower(), target.path, target.query)
            if key not in seen:
                seen.add(key)
                targets.append(target)
    return targets


def widget_lines(html, page_url, link_shape):
    soup = BeautifulSoup(html or "", "html.parser")
    grids = [node for node in soup.find_all(True) if GRID_CLASS in _classes(node)]
    if not grids:
        marked = [node for node in soup.find_all(True) if any(WIDGET_MARK in name.casefold() for name in _classes(node))]
        return ["- Widgets: no grid on the page, elements with a widget class: %d" % len(marked)]
    items = [node for node in soup.find_all(True) if GRID_ITEM_CLASS in _classes(node)]
    lines = ["- Widgets: %d grid(s) with %d item(s)" % (len(grids), len(items))]
    lines.extend(_widget_line(number, item, page_url, link_shape) for number, item in enumerate(items[:MAX_WIDGETS], 1))
    if len(items) > MAX_WIDGETS:
        lines.append("- Widgets skipped: %d beyond the limit of %d" % (len(items) - MAX_WIDGETS, MAX_WIDGETS))
    return lines


def _source_value(node):
    return str(node.get("src") or node.get("data") or "").strip()


def embedded_sources(html, page_url, link_shape):
    page = urlsplit(page_url or "")
    shown = []
    own = []
    for node in BeautifulSoup(html or "", "html.parser").find_all(SOURCE_TAGS):
        value = _source_value(node)
        if not value or value.startswith(("data:", "blob:", "javascript:")):
            continue
        target = _split(value, page_url)
        if target is None or target.scheme not in ("http", "https"):
            continue
        if target.netloc.lower() == page.netloc.lower():
            entry = "%s %s" % (node.name, link_shape(target.path))
            if node.name in FRAME_TAGS and not target.query and target.path.startswith(ROOT) and target.path not in own:
                own.append(target.path)
        else:
            entry = "%s <other host>%s" % (node.name, valueshape.link_shape(target.path))
        if entry not in shown:
            shown.append(entry)
    if not shown:
        return [], own
    return ["- Embedded sources: " + " | ".join(shown[:MAX_SOURCES])], own


def _frame_targets(html, page_url):
    for node in BeautifulSoup(html or "", "html.parser").find_all(("iframe", "frame")):
        value = _source_value(node)
        target = _split(value, page_url) if value else None
        if target is not None:
            yield target


def first_foreign_frame(html, page_url):
    page = urlsplit(page_url or "")
    for target in _frame_targets(html, page_url):
        if target.scheme == "https" and target.netloc and target.netloc.lower() != page.netloc.lower():
            return target.geturl().split("#", 1)[0]
    return ""


def first_own_frame(html, page_url):
    page = urlsplit(page_url or "")
    for target in _frame_targets(html, page_url):
        if target.netloc.lower() == page.netloc.lower() and target.path.startswith(ROOT):
            return target.path
    return ""


def client_redirect(html, page_url):
    soup = BeautifulSoup(html or "", "html.parser")
    for node in soup.find_all("meta"):
        if str(node.get("http-equiv") or "").strip().lower() == "refresh":
            found = META_REFRESH_TARGET.search(str(node.get("content") or ""))
            if found:
                return "meta refresh", urljoin(page_url or "", found.group(1))
    for node in soup.find_all("script", src=False):
        found = SCRIPT_REDIRECT.search(node.string or "")
        if found:
            return "script", urljoin(page_url or "", (found.group(1) or found.group(2)).replace("\\/", "/"))
    return "", ""


def _frame_option(value):
    word = str(value or "").strip().split()[0].upper() if str(value or "").strip() else ""
    return word.lower() if word in FRAME_OPTIONS else ("other" if word else "not set")


def _frame_ancestors(policy):
    for directive in str(policy or "").split(";"):
        parts = directive.split()
        if parts and parts[0].lower() == "frame-ancestors":
            sources = [part if part.lower() in FRAME_SOURCES else "<host>" for part in parts[1:]]
            return " ".join(sources) or "empty"
    return "not set"


def frame_line(answer):
    headers = getattr(answer, "headers", None) or {}
    options = headers.get("X-Frame-Options") or headers.get("x-frame-options")
    policy = headers.get("Content-Security-Policy") or headers.get("content-security-policy")
    return "- Framing: x-frame-options %s, frame-ancestors %s" % (_frame_option(options), _frame_ancestors(policy))


DIGITS = re.compile(r"\d+")
CARD_CLASS = "card"
BADGE_PARTS = frozenset({"badge", "label", "tag", "status", "state"})
MAX_CARDS = 8
MAX_CARD_BADGES = 4
MAX_CARD_KEYS = 8
UMLAUTS = str.maketrans({"\u00e4": "ae", "\u00f6": "oe", "\u00fc": "ue", "\u00df": "ss"})
TEXT_WORD = re.compile(r"[a-z]+")
TEXT_DATE = re.compile(r"\b\d{1,2}\.\s?\d{1,2}\.(?:\s?\d{2,4})?|\b\d{4}-\d{2}-\d{2}\b")


def _class_parts(node):
    return {part.casefold() for name in _classes(node) for part in re.split(r"[-_]", name) if part}


def _status_text(node):
    words = TEXT_WORD.findall(" ".join(node.get_text(" ").split()).casefold().translate(UMLAUTS))
    return " ".join(word if word in FORM_STATUS_WORDS else valueshape.WORD_MARK for word in words[:4]) or "-"


def _class_label(node):
    return ".".join([node.name] + [DIGITS.sub("<n>", code_text(placeholders(name))) for name in _classes(node)[:3]])


def _unique(values):
    return list(dict.fromkeys(value for value in values if value))


def _card_data_kinds(node):
    found = []
    for item in [node] + node.find_all(True):
        if item.name == "time":
            found.append("time datetime" if item.get("datetime") else "time")
        for name, value in item.attrs.items():
            if name.startswith("data-"):
                kind = "date" if TEXT_DATE.search(str(value)) else "number" if str(value).strip().isdigit() else "text"
                found.append("%s(%s)" % (DIGITS.sub("<n>", code_text(placeholders(name))), kind))
    return _unique(found)


def card_lines(html, page_url, link_shape):
    soup = BeautifulSoup(html or "", "html.parser")
    marked = [node for node in soup.find_all(True) if CARD_CLASS in {name.casefold() for name in _classes(node)} and not _in_navigation(node)]
    known = {id(node) for node in marked}
    cards = [node for node in marked if not any(id(parent) in known for parent in node.parents)]
    lines = ["- Cards: %d" % len(cards)]
    for number, card in enumerate(cards[:MAX_CARDS], 1):
        nodes = card.find_all(True)
        badges = _unique("%s '%s'" % (_class_label(node), _status_text(node)) for node in nodes if _class_parts(node) & BADGE_PARTS)
        paths = [_same_host_path(node.get("href"), page_url) for node in nodes if node.name == "a" and node.get("href")]
        links = _unique(link_shape(path) for path in paths if path)
        text = " ".join(card.get_text(" ").split())
        lines.append("- Card %d %s: headings %s; badges %s; links %s; data %s; text %d chars, dates %d" % (
            number, _class_label(card),
            ", ".join(_unique(_class_label(node) for node in nodes if node.name in HEADING_TAGS or set(_classes(node)) & set(HEADING_CLASSES))) or "-",
            " | ".join(badges[:MAX_CARD_BADGES]) or "-", " | ".join(links[:MAX_NOTICE_LINKS]) or "-",
            ", ".join(_card_data_kinds(card)[:MAX_CARD_KEYS]) or "-", len(text), len(TEXT_DATE.findall(text)),
        ))
    if len(cards) > MAX_CARDS:
        lines.append("- Cards skipped: %d beyond the limit of %d" % (len(cards) - MAX_CARDS, MAX_CARDS))
    return lines


def _in_navigation(node):
    for parent in node.parents:
        if getattr(parent, "name", None) is None:
            continue
        if parent.name == "nav" or str(parent.get("role") or "").lower() == "navigation":
            return True
        marks = [str(parent.get("id") or "")] + [str(name) for name in parent.get("class") or []]
        if any(NAVIGATION_MARK.search(mark) for mark in marks):
            return True
    return False


def _notice_block(node):
    classes = {str(name).casefold() for name in node.get("class") or []}
    return bool(classes & NOTICE_CLASSES) or str(node.get("role") or "").lower() in NOTICE_ROLES


def _block_label(node):
    label = node.name
    if node.get("id"):
        label += "#" + code_text(placeholders(str(node.get("id"))))
    classes = [code_text(placeholders(name)) for name in (node.get("class") or [])[:2]]
    return label + ("." + ".".join(classes) if classes else "")


def _heading(node):
    found = node.find(HEADING_TAGS) or node.find(class_=lambda value: value in HEADING_CLASSES) or node.find("strong")
    return label_shape(found.get_text(" ")) if found is not None else ""


def notice_blocks(html, page_url, link_shape):
    soup = BeautifulSoup(html or "", "html.parser")
    chosen = []
    for node in soup.find_all(True):
        if not _notice_block(node) or any(parent in chosen for parent in node.parents) or _in_navigation(node):
            continue
        chosen.append(node)
    lines = ["- Blocks: %d" % len(chosen)]
    for number, node in enumerate(chosen[:MAX_NOTICE_BLOCKS], 1):
        links = []
        for anchor in node.find_all("a", href=True):
            path = _same_host_path(anchor.get("href"), page_url)
            shape = link_shape(path) if path else ""
            if shape and shape not in links:
                links.append(shape)
        forms = []
        for form in node.find_all("form"):
            entry = "%s %s" % (str(form.get("method") or "get").upper(), link_shape(path_only(form.get("action") or "")) or "-")
            if entry not in forms:
                forms.append(entry)
        lines.append("- Block %d %s: heading '%s', links %s, forms %s" % (
            number, _block_label(node), _heading(node) or "-", " | ".join(links[:MAX_NOTICE_LINKS]) or "-", " | ".join(forms) or "-",
        ))
    if len(chosen) > MAX_NOTICE_BLOCKS:
        lines.append("- Blocks skipped: %d beyond the limit of %d" % (len(chosen) - MAX_NOTICE_BLOCKS, MAX_NOTICE_BLOCKS))
    return lines
