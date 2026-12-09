"""The budget check of scripts/perf_gate.py: what counts as over, and what is not checked."""
import json

from scripts import perf_gate

MEASURED = {
    "server": {"api_items_page_ms": 18.0},
    "desktop": {"cold_first_card_ms": 350.0, "scroll_fps": 59.0, "cold_api_requests": 6.0},
}


def test_a_ceiling_is_broken_from_above_and_the_frame_rate_floor_from_below():
    budget = {"_about": "not a profile", "server": {"api_items_page_ms": 50},
              "desktop": {"cold_first_card_ms": 900, "scroll_fps": 45, "cold_api_requests": 7}}
    assert perf_gate.over_budget(MEASURED, budget) == []

    slower = {"server": {"api_items_page_ms": 50.1},
              "desktop": {"cold_first_card_ms": 900.0, "scroll_fps": 44.9, "cold_api_requests": 8.0}}
    assert perf_gate.over_budget(slower, budget) == [
        "server.api_items_page_ms: 50.1 (budget 50)", "desktop.scroll_fps: 44.9 (budget 45)",
        "desktop.cold_api_requests: 8.0 (budget 7)"]


def test_a_profile_left_out_of_the_run_is_not_held_against_it():
    """--profiles desktop measures the server and the desktop: the phones' budgets say nothing then."""
    budget = json.loads(perf_gate.BUDGET.read_text(encoding="utf-8"))
    assert {"desktop", "phone_slow", "phone_webkit", "server"} <= set(budget)
    passing = {profile: {metric: (limit + 1 if metric.endswith("_fps") else limit) for metric, limit in budget[profile].items()}
               for profile in ("server", "desktop")}
    assert perf_gate.over_budget(passing, budget) == []


def test_a_budgeted_number_missing_from_a_measured_profile_and_a_profile_that_does_not_exist_both_fail():
    assert perf_gate.over_budget(MEASURED, {"desktop": {"cold_first_card_ms": 900, "open_item_again_ms": 200}}) == [
        "desktop.open_item_again_ms: not measured"]
    assert perf_gate.over_budget(MEASURED, {"dekstop": {"cold_first_card_ms": 900}}) == [
        "dekstop: the budget names a profile that does not exist"]

