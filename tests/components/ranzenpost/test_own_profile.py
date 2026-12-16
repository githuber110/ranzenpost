from datetime import timedelta

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ranzenpost.api import Info
from custom_components.ranzenpost.const import CONF_CHILDREN, CONF_SCAN_INTERVAL, DOMAIN, TRIGGER_MODULES
from custom_components.ranzenpost.device_trigger import async_get_triggers
from custom_components.ranzenpost.entity import child_slug

from . import SCHOOL, SECOND_SCHOOL, find_device, info_with_schools, make_entry, mock_addon, school_of, setup_entry

OWN = f"{SECOND_SCHOOL}:own:640001"
OWN_ENTITIES = {
    "binary_sensor.ranzenpost_noa_school_day_today",
    "binary_sensor.ranzenpost_noa_timetable_changed_today",
    "calendar.ranzenpost_noa_exams",
    "calendar.ranzenpost_noa_lessons",
    "event.ranzenpost_noa_timetable_changed",
    "sensor.ranzenpost_noa_changes_today",
    "sensor.ranzenpost_noa_current_lesson",
    "sensor.ranzenpost_noa_exams_upcoming",
    "sensor.ranzenpost_noa_next_exam",
    "sensor.ranzenpost_noa_next_lesson",
    "sensor.ranzenpost_noa_next_school_day",
    "sensor.ranzenpost_noa_school_end_today",
    "sensor.ranzenpost_noa_timetable_last_updated",
}


def family():
    return school_of(SCHOOL, "Sample School", "school.example", [("child-1", "Alex Example", "5a")])


def info_with_own_profile():
    account = school_of(SECOND_SCHOOL, "Other School", "other.example", [("own:640001", "Noa Beispiel", "6B")])
    account["children"][0]["own_profile"] = True
    return info_with_schools(family(), account)


def info_with_linked_child():
    return info_with_schools(family(), school_of(SECOND_SCHOOL, "Other School", "other.example", [("child-9", "Robin Example", "3b")]))


async def poll(hass, frozen_now):
    frozen_now.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def entities_named(hass, name):
    return {entry.entity_id for entry in er.async_get(hass).entities.values() if entry.platform == DOMAIN and f"ranzenpost_{name}_" in entry.entity_id}


async def test_the_own_profile_gets_the_timetable_entities_and_nothing_else(hass, aioclient_mock, frozen_now):
    entry = await setup_entry(hass, aioclient_mock, info=info_with_own_profile())
    assert entities_named(hass, "noa") == OWN_ENTITIES
    assert {f"sensor.ranzenpost_alex_{key}" for key in ("unread_letters", "unread_posts", "open_absences")} <= entities_named(hass, "alex")
    for key in ("unread_letters", "unread_posts"):
        assert hass.states.get(f"sensor.ranzenpost_school_other_school_{key}") is not None
    device = find_device(dr.async_get(hass), (DOMAIN, f"child:{entry.entry_id}:{OWN}"))
    offered = {trigger["type"] for trigger in await async_get_triggers(hass, device.id)}
    assert offered and {TRIGGER_MODULES[kind] for kind in offered} == {"timetable"}


async def test_a_child_linked_later_takes_the_device_the_entities_and_the_choice_away(hass, aioclient_mock, frozen_now):
    options = {CONF_SCAN_INTERVAL: 60, CONF_CHILDREN: [OWN]}
    entry = await setup_entry(hass, aioclient_mock, info=info_with_own_profile(), options=options)
    assert entities_named(hass, "noa") == OWN_ENTITIES

    aioclient_mock.clear_requests()
    mock_addon(aioclient_mock, info=info_with_linked_child())
    await poll(hass, frozen_now)

    assert entities_named(hass, "noa") == set()
    assert find_device(dr.async_get(hass), (DOMAIN, f"child:{entry.entry_id}:{OWN}")) is None
    assert entry.options[CONF_CHILDREN] == []
    assert "sensor.ranzenpost_robin_unread_letters" in entities_named(hass, "robin")


async def test_entities_an_older_integration_made_for_the_profile_are_removed(hass, aioclient_mock, frozen_now):
    entry = make_entry({})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for platform, key in (("sensor", "unread_letters"), ("sensor", "unread_posts"), ("sensor", "open_absences"), ("sensor", "next_absence"), ("calendar", "absences")):
        for owner in (OWN, f"{SCHOOL}:child-1"):
            registry.async_get_or_create(platform, DOMAIN, f"{DOMAIN}_{entry.entry_id}_{owner}_{key}", config_entry=entry)
    info = info_with_own_profile()
    info["schools"][1]["modules_known"] = False
    mock_addon(aioclient_mock, info=info)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    listed = {item.unique_id for item in er.async_entries_for_config_entry(registry, entry.entry_id)}
    own = {unique_id.rsplit(f"{OWN}_", 1)[1] for unique_id in listed if OWN in unique_id}
    assert own and not own & {"unread_letters", "unread_posts", "open_absences", "next_absence", "absences"}
    assert f"{DOMAIN}_{entry.entry_id}_{SCHOOL}:child-1_open_absences" in listed


async def test_a_profile_with_the_same_first_name_leaves_the_linked_child_alone(hass, aioclient_mock, frozen_now):
    info = info_with_own_profile()
    info["schools"][1]["children"].insert(0, dict(info["schools"][1]["children"][0], key=f"{SECOND_SCHOOL}:own:640002", name="Alex Zwei"))
    info["schools"][1]["children"][1]["name"] = "Alex Beispiel"
    entry = await setup_entry(hass, aioclient_mock, info=info)
    devices = dr.async_get(hass)
    assert find_device(devices, (DOMAIN, f"child:{entry.entry_id}:{SCHOOL}:child-1")).name == "Ranzenpost Alex"
    assert find_device(devices, (DOMAIN, f"child:{entry.entry_id}:{OWN}")).name == "Ranzenpost Alex (Other School)"
    registry = er.async_get(hass)
    of = lambda owner: registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_{entry.entry_id}_{owner}_next_lesson")
    assert of(f"{SCHOOL}:child-1") == "sensor.ranzenpost_alex_next_lesson"
    assert of(f"{SECOND_SCHOOL}:own:640002") == "sensor.ranzenpost_alex_other_school_next_lesson"
    assert of(OWN) == "sensor.ranzenpost_alex_other_school_next_lesson_2"


def test_the_entity_slug_of_the_profile_never_takes_the_one_of_a_child():
    info = info_with_own_profile()
    info["schools"][1]["children"][0]["name"] = "Alex Beispiel"
    info["schools"][1]["children"].append({"key": f"{SECOND_SCHOOL}:child-9", "name": "Alex Other", "class_name": "3b"})
    parsed = Info.from_json(info)
    assert [child_slug(parsed, child) for child in parsed.children] == ["alex_sample_school", "alex_other_school_own", "alex_other_school"]


async def test_a_school_that_is_away_for_a_moment_keeps_the_device(hass, aioclient_mock, frozen_now):
    entry = await setup_entry(hass, aioclient_mock, info=info_with_own_profile())
    aioclient_mock.clear_requests()
    mock_addon(aioclient_mock, info=info_with_schools(family()))
    await poll(hass, frozen_now)
    assert find_device(dr.async_get(hass), (DOMAIN, f"child:{entry.entry_id}:{OWN}")) is not None
