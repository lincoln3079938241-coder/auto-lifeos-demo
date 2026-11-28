from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest
from sqlalchemy import func, select

from agent.graph import run_agent
from agent.state import initial_state
from database import transactions
from database.models import (
    AuditLog, CanonicalFood, DietRecord, InventoryTransaction, InventoryTransactionLine, MealPlanRecord,
)
from database.repositories import get_actual_nutrition, list_inventory, save_diet_record, save_meal_plan
from database.seed import DEMO_USER_ID
from database.session import bind_database, get_session
from services.experiments import PUBLIC_ROOT, run_workflow_evaluation
from services.inventory_editor import update_inventory_item
from services.nutrition import estimate_actual_nutrition
from session_store import SessionWorkspace


QUERY = "今晚想吃高蛋白、低脂、30分钟以内可以完成的食物。"


@pytest.fixture
def workspace():
    workspace = SessionWorkspace()
    try:
        workspace.activate()
        yield workspace
    finally:
        workspace.close()


def chicken() -> dict:
    with get_session() as session:
        return next(row for row in list_inventory(session, DEMO_USER_ID)
                    if row["canonical_item_id"] == "chicken_breast")


def set_chicken_quantity(workspace: SessionWorkspace, quantity: float) -> None:
    item = chicken()
    with get_session() as session:
        update_inventory_item(session, workspace.session_id, DEMO_USER_ID, item["pantry_item_id"],
                              quantity=quantity, unit=item["unit"], expiration_date=item["expiration_date"],
                              location=item["location"])


def first_confirmed(workspace: SessionWorkspace) -> dict:
    proposed = run_agent(initial_state(workspace.session_id, DEMO_USER_ID, QUERY))
    return run_agent(dict(proposed, first_confirmation=True))


def records() -> tuple[int, int, int, int, int]:
    with get_session() as session:
        return (
            session.scalar(select(func.count()).select_from(InventoryTransaction)),
            session.scalar(select(func.count()).select_from(InventoryTransactionLine)),
            session.scalar(select(func.count()).select_from(MealPlanRecord)),
            session.scalar(select(func.count()).select_from(DietRecord)),
            session.scalar(select(func.count()).select_from(AuditLog)
                           .where(AuditLog.event_type == "meal_execution_committed")),
        )


def test_confirmed_meal_replay_survives_inventory_change(workspace: SessionWorkspace) -> None:
    assert chicken()["quantity"] == 1500
    approved = first_confirmed(workspace)
    assert chicken()["quantity"] == 1500
    request = dict(approved, second_confirmation=True)
    first = run_agent(deepcopy(request))
    assert first["transaction_id"]
    assert chicken()["quantity"] == 1320
    recorded = records()
    assert recorded[0] == recorded[2] == recorded[3] == recorded[4] == 1

    repeated = run_agent(deepcopy(request))
    assert repeated["transaction_id"] == first["transaction_id"]
    assert repeated["transaction_replayed"] is True
    assert chicken()["quantity"] == 1320
    assert records() == recorded

    set_chicken_quantity(workspace, 1)
    repeated_after_edit = run_agent(deepcopy(request))
    assert repeated_after_edit["transaction_id"] == first["transaction_id"]
    assert repeated_after_edit["proposed_plan"] == first["proposed_plan"]
    assert chicken()["quantity"] == 1


@pytest.mark.parametrize(("amount", "unit"), [(90, "g"), (0.09, "kg")])
def test_edited_consumption_records_actual_nutrition(workspace: SessionWorkspace, amount: float, unit: str) -> None:
    approved = first_confirmed(workspace)
    plan = approved["proposed_plan"]
    usages = deepcopy(approved["actual_consumption"])
    usage = next(item for item in usages if item["canonical_item_id"] == "chicken_breast")
    usage.update(amount=amount, unit=unit)

    result = run_agent(dict(approved, actual_consumption=usages, second_confirmation=True))

    assert result["transaction_id"]
    assert chicken()["quantity"] == 1410
    with get_session() as session:
        stored_plan = json.loads(session.get(MealPlanRecord, plan["plan_id"]).plan_json)
        record = session.scalar(select(DietRecord).where(DietRecord.meal_plan_id == plan["plan_id"]))
        actual = get_actual_nutrition(session, DEMO_USER_ID, plan["plan_id"])
    assert stored_plan["calories_kcal"] == 365.0
    assert stored_plan["protein_g"] == 61.4
    assert json.loads(record.consumption_json) == usages
    assert actual["basis"] == "actual_consumption"
    assert actual["calories_kcal"] == 216.5
    assert actual["protein_g"] == 33.5
    assert actual["unestimated_food_ids"] == []


def test_zero_use_is_excluded_from_stock_and_diet_even_on_replay(workspace: SessionWorkspace) -> None:
    approved = first_confirmed(workspace)
    usages = deepcopy(approved["actual_consumption"])
    skipped = next(item for item in usages if item["canonical_item_id"] == "chicken_breast")
    skipped["amount"] = 0
    consumed = [item for item in usages if item["amount"] > 0]
    before = chicken()

    result = run_agent(dict(approved, actual_consumption=usages, second_confirmation=True))
    assert result["transaction_id"]
    assert chicken()["quantity"] == before["quantity"] == 1500
    assert chicken()["version"] == before["version"]
    assert records() == (1, 1, 1, 1, 1)
    with get_session() as session:
        record = session.scalar(select(DietRecord))
        actual = get_actual_nutrition(session, DEMO_USER_ID, result["proposed_plan"]["plan_id"])
        assert json.loads(record.consumption_json) == consumed
        assert actual["calories_kcal"] == 68.0
        assert actual["unestimated_food_ids"] == []

    replay = run_agent(dict(approved, actual_consumption=consumed, second_confirmation=True))
    assert replay["transaction_id"] == result["transaction_id"]
    assert replay["transaction_replayed"] is True
    assert records() == (1, 1, 1, 1, 1)
    conflicting = run_agent(dict(approved, actual_consumption=[], second_confirmation=True))
    assert conflicting["transaction_id"] is None
    assert "不同的确认内容" in conflicting["error"]
    assert records() == (1, 1, 1, 1, 1)


@pytest.mark.parametrize("explicit_zeros", [False, True])
def test_explicit_empty_meal_never_deducts_planned_quantities(workspace: SessionWorkspace,
                                                       explicit_zeros: bool) -> None:
    approved = first_confirmed(workspace)
    assert approved["actual_consumption"]
    usages = [dict(item, amount=0) for item in approved["actual_consumption"]] if explicit_zeros else []
    before = chicken()

    result = run_agent(dict(approved, actual_consumption=usages, second_confirmation=True))
    assert result["actual_consumption"] == usages
    assert result["execution_skipped"] is True
    assert result["transaction_id"] is None
    assert result["error"] is None
    assert "本餐未使用食材" in result["final_message"]
    assert chicken()["quantity"] == before["quantity"]
    assert chicken()["version"] == before["version"]
    assert records() == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("amount", [-1, float("nan"), float("inf")])
def test_invalid_consumption_cannot_be_treated_as_unused(workspace: SessionWorkspace, amount: float) -> None:
    approved = first_confirmed(workspace)
    usages = [dict(item, amount=amount) for item in approved["actual_consumption"]]
    result = run_agent(dict(approved, actual_consumption=usages, second_confirmation=True))
    assert result["transaction_id"] is None
    assert result["execution_skipped"] is False
    assert "有限非负数" in result["error"]
    assert chicken()["quantity"] == 1500
    assert records() == (0, 0, 0, 0, 0)


def test_liquid_estimate_uses_the_same_reference_for_liters_and_milliliters() -> None:
    inventory = [{"canonical_item_id": "milk", "unit": "l",
                  "calories_per_100g": 61, "protein_per_100g": 3.2,
                  "carbs_per_100g": 4.8, "fat_per_100g": 3.3}]
    for amount, unit in [(0.2, "l"), (200, "ml")]:
        estimate = estimate_actual_nutrition([{"canonical_item_id": "milk", "amount": amount, "unit": unit}], inventory)
        assert estimate["calories_kcal"] == 122.0
        assert estimate["protein_g"] == 6.4


def test_actual_nutrition_reports_ingredients_without_estimates(workspace: SessionWorkspace) -> None:
    approved = first_confirmed(workspace)
    with get_session() as session, session.begin():
        session.get(CanonicalFood, "chicken_breast").protein_per_100g = None

    result = run_agent(dict(approved, second_confirmation=True))

    assert result["transaction_id"]
    assert chicken()["quantity"] == 1320
    with get_session() as session:
        actual = get_actual_nutrition(session, DEMO_USER_ID, approved["proposed_plan"]["plan_id"])
    assert actual["unestimated_food_ids"] == ["chicken_breast"]
    assert actual["calories_kcal"] == 68.0


def test_revised_plan_requires_fresh_confirmations(workspace: SessionWorkspace) -> None:
    approved = first_confirmed(workspace)
    set_chicken_quantity(workspace, 1)
    result = run_agent(dict(approved, second_confirmation=True))
    assert result["proposed_plan"]["plan_id"] != approved["proposed_plan"]["plan_id"]
    assert result["first_confirmation"] is None
    assert result["second_confirmation"] is None
    assert result["actual_consumption"] is None
    assert result["transaction_id"] is None
    assert result["confirmation_reset_reason"]
    assert chicken()["quantity"] == 1
    assert records() == (0, 0, 0, 0, 0)


def test_conflicting_replay_does_not_change_the_original_meal(workspace: SessionWorkspace) -> None:
    request = dict(first_confirmed(workspace), second_confirmation=True)
    first = run_agent(deepcopy(request))
    assert first["transaction_id"]
    recorded = records()
    changed = deepcopy(request)
    changed["actual_consumption"][0]["amount"] += 1
    result = run_agent(changed)
    assert result["transaction_id"] is None
    assert "不同的确认内容" in result["error"]
    assert chicken()["quantity"] == 1320
    assert records() == recorded


def test_failure_after_inventory_updates_rolls_back_all_meal_writes(workspace: SessionWorkspace,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    request = dict(first_confirmed(workspace), second_confirmation=True)
    save_diet_record = transactions.save_diet_record

    def fail_after_flush(session, *args, **kwargs):
        save_diet_record(session, *args, **kwargs)
        session.flush()
        raise RuntimeError("simulated diet record failure")

    with monkeypatch.context() as patch:
        patch.setattr(transactions, "save_diet_record", fail_after_flush)
        failed = run_agent(deepcopy(request))
    assert failed["transaction_id"] is None
    assert "未能保存" in failed["error"]
    assert chicken()["quantity"] == 1500
    assert records() == (0, 0, 0, 0, 0)

    succeeded = run_agent(deepcopy(request))
    assert succeeded["transaction_id"]
    assert chicken()["quantity"] == 1320
    with get_session() as session:
        actual = get_actual_nutrition(session, DEMO_USER_ID, request["proposed_plan"]["plan_id"])
        assert actual["basis"] == "actual_consumption"


def test_concurrent_confirmation_writes_once(workspace: SessionWorkspace) -> None:
    approved = first_confirmed(workspace)
    simultaneous = Barrier(2, timeout=5)

    def execute() -> tuple[str | None, bool]:
        bind_database(workspace.database_path)
        with get_session() as session:
            simultaneous.wait()
            return transactions.execute_confirmed_meal(
                session, workspace.session_id, DEMO_USER_ID, QUERY, approved["proposed_plan"],
                approved["actual_consumption"],
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute)
        second = pool.submit(execute)
        transaction_ids, replayed = zip(first.result(timeout=8), second.result(timeout=8))
    assert len(set(transaction_ids)) == 1
    assert sorted(replayed) == [False, True]
    assert chicken()["quantity"] == 1320
    recorded = records()
    assert recorded[0] == recorded[2] == recorded[3] == recorded[4] == 1


def test_replay_of_reversed_meal_cannot_deduct_again(workspace: SessionWorkspace) -> None:
    request = dict(first_confirmed(workspace), second_confirmation=True)
    first = run_agent(deepcopy(request))
    assert chicken()["quantity"] == 1320
    with get_session() as session:
        transactions.undo_transaction(session, first["transaction_id"], workspace.session_id)
    with get_session() as session:
        actual = get_actual_nutrition(session, DEMO_USER_ID, request["proposed_plan"]["plan_id"])
        assert actual["calories_kcal"] == 365.0
    assert chicken()["quantity"] == 1500
    result = run_agent(deepcopy(request))
    assert result["transaction_id"] is None
    assert "已撤销" in result["error"]
    assert chicken()["quantity"] == 1500


def test_legacy_completed_meal_can_be_replayed(workspace: SessionWorkspace) -> None:
    request = dict(first_confirmed(workspace), second_confirmation=True)
    plan = request["proposed_plan"]
    usages = request["actual_consumption"]
    legacy = {key: plan[key] for key in ("calories_kcal", "protein_g", "carbs_g", "fat_g")}
    with get_session() as session:
        old_id = transactions.execute_deduction(session, DEMO_USER_ID, plan["plan_id"], usages)
        save_meal_plan(session, DEMO_USER_ID, QUERY, plan["plan_id"], json.dumps(plan), status="executed")
        save_diet_record(session, DEMO_USER_ID, plan["plan_id"], usages, legacy)
    recorded = records()

    result = run_agent(deepcopy(request))
    assert result["transaction_id"] == old_id
    assert result["transaction_replayed"] is True
    assert records() == recorded
    assert chicken()["quantity"] == 1320
    with get_session() as session:
        assert get_actual_nutrition(session, DEMO_USER_ID, plan["plan_id"]) is None
        record = session.scalar(select(DietRecord).where(DietRecord.meal_plan_id == plan["plan_id"]))
        assert json.loads(record.estimated_nutrition_json) == legacy


def test_published_scenario_trace_is_reproducible_and_isolated(workspace: SessionWorkspace) -> None:
    set_chicken_quantity(workspace, 997)
    recorded_trace = PUBLIC_ROOT / "docs" / "workflow-evaluation.json"
    replay = run_workflow_evaluation()
    assert replay == json.loads(recorded_trace.read_text(encoding="utf-8"))
    assert all(all(row["checks"].values()) for row in replay)
    assert chicken()["quantity"] == 997
    assert records() == (0, 0, 0, 0, 0)
