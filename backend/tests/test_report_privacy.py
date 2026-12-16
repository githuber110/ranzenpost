import pytest

from app import diagnostics, namebook
from app.store import Store
from tests.support import add_school

LINE = "2026-01-01 08:00:00,000 INFO app.timetable_source: school#a1b2c3d4 child#500001 substitutions, changed 0"


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(namebook, "BOOK", namebook.NameBook(tmp_path / "names.json"))


def test_a_child_number_becomes_a_label_that_only_this_installation_can_make(book, tmp_path, monkeypatch):
    shown = diagnostics.without_child_numbers(LINE)
    assert "500001" not in shown and "school#a1b2c3d4" in shown
    assert shown == diagnostics.without_child_numbers(LINE)
    assert shown == diagnostics.without_child_numbers(shown)
    assert shown != diagnostics.without_child_numbers(LINE.replace("500001", "500002"))
    monkeypatch.setattr(namebook, "BOOK", namebook.NameBook(tmp_path / "other.json"))
    assert shown != diagnostics.without_child_numbers(LINE)


@pytest.mark.parametrize("child_id", [
    "7",
    "31",
    "500001",
    "own:12",
    "own:500001",
    "c-31_b",
    "a1b2c3d4-aaaa-4bbb-8ccc-000000000001",
    "11111111-aaaa-4bbb-8ccc-000000000001",
    "letters:mia-muster",
    "letters:zoë-muster",
])
@pytest.mark.parametrize("after", [" failed", ": gone, kept", ", kept", ""])
def test_a_child_id_of_any_shape_becomes_a_label(book, child_id, after):
    line = "poll school#a1b2c3d4 timetable child#%s%s" % (child_id, after)
    label = "child#~" + namebook.short_label(child_id)
    assert diagnostics.without_child_numbers(line) == "poll school#a1b2c3d4 timetable " + label + after
    assert diagnostics.without_child_numbers(label + after) == label + after


def test_without_a_name_book_the_number_is_hidden(monkeypatch):
    monkeypatch.setattr(namebook, "BOOK", None)
    assert "child#~hidden " in diagnostics.without_child_numbers(LINE)


def test_the_exported_log_carries_no_child_number(book):
    assert "500001" not in "\n".join(diagnostics._log_lines([LINE]))


def test_every_school_gets_its_own_share_of_the_report_time(tmp_path, monkeypatch):
    budgets = []

    def section(index, connection, structure, today, module, budget):
        budgets.append(budget)
        return [], diagnostics.RedactionWords()

    monkeypatch.setattr(diagnostics, "school_section", section)
    monkeypatch.setattr(diagnostics, "_registry_without_network", lambda connection: {"iserv_version": ""})
    made = []
    monkeypatch.setattr(diagnostics, "CrawlBudget", lambda seconds: made.append(round(seconds)) or object())
    store = Store(tmp_path / "data")
    for number in range(3):
        add_school(store, "https://school-%d.example" % number)
    service = type("Service", (), {"store": store, "connections": lambda self: store.connections()})()
    diagnostics.build_report(service, log_lines=[], versions={})
    assert made == [50, 75, 90]
    assert len({id(budget) for budget in budgets}) == 3


@pytest.mark.parametrize("left, schools, seconds", [(150, 1, 90), (150, 2, 75), (150, 3, 50), (40, 2, 20), (0, 1, 0), (-30, 2, 0)])
def test_a_school_gets_no_more_than_its_share_of_what_is_left(left, schools, seconds):
    assert diagnostics.school_seconds(left, schools) == seconds
