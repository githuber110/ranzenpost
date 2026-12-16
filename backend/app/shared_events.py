from . import modules
from .iserv.school_calendar import event_key
from .store import host_of

SHARED_WITH = "shared_with"


def shared_key(event):
    if not isinstance(event, dict) or event.get("shared") is not True:
        return None
    return (
        event_key(event, event.get("source") or event.get("calendar")),
        event.get("title"),
        event.get("end"),
        event.get("all_day") is True,
        event.get("location"),
        event.get("description"),
        event.get("invitation_open") is True,
    )


def once_per_school(groups):
    kept = {}
    listed = {}
    for connection_id, host, events in groups:
        own = listed.setdefault(connection_id, [])
        for event in events:
            key = shared_key(event)
            if key is None or not host:
                own.append(event)
                continue
            first = kept.get((host, key))
            if first is None:
                first = dict(event)
                first[SHARED_WITH] = []
                kept[(host, key)] = first
                own.append(first)
            elif connection_id not in first[SHARED_WITH] and not any(item is first for item in own):
                first[SHARED_WITH].append(connection_id)
    return listed


def _host(entry):
    return host_of(entry.get("school_url")).casefold()


def _calendar_offered(store, connection_id):
    return modules.available(store.connection_store(connection_id).load_modules(), modules.CALENDAR)


def events_of_account(store, snapshot, connection_id, accounts):
    stored = (snapshot or {}).get("schools")
    stored = stored if isinstance(stored, dict) else {}
    entries = store.connections()
    host = next((_host(entry) for entry in entries if entry["id"] == connection_id), "")
    groups = []
    for entry in entries:
        own = entry["id"] == connection_id
        if not own and (entry["id"] not in accounts or _host(entry) != host or not entry.get("setup_complete") or not _calendar_offered(store, entry["id"])):
            continue
        slot = stored.get(entry["id"])
        events = slot.get("events") if isinstance(slot, dict) else None
        groups.append((entry["id"], host, events if isinstance(events, list) else []))
    return once_per_school(groups).get(connection_id, [])
