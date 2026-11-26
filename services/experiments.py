from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from agent.graph import run_agent
from agent.state import initial_state
from database.models import AuditLog, DietRecord, InventoryTransaction, MealPlanRecord
from database.repositories import list_inventory
from database.seed import DEMO_USER_ID
from database.session import get_session
from database.transactions import undo_transaction
from services.inventory_editor import update_inventory_item
from session_store import SessionWorkspace


PUBLIC_ROOT = Path(__file__).resolve().parents[1]
QUERY = "今晚想吃高蛋白、低脂、30分钟以内可以完成的食物。"


@contextmanager
def _sample_workspace():
    workspace = SessionWorkspace()
    try:
        workspace.activate()
        yield workspace
    finally:
        workspace.close()


def _chicken(session: Session) -> dict:
    return next(row for row in list_inventory(session, DEMO_USER_ID)
                if row["canonical_item_id"] == "chicken_breast")


def _snapshot(step: str) -> dict:
    with get_session() as session:
        return {
            "step": step,
            "stock_g": _chicken(session)["quantity"],
            "transactions": session.scalar(select(func.count()).select_from(InventoryTransaction)),
            "meal_plans": session.scalar(select(func.count()).select_from(MealPlanRecord)),
            "diet_records": session.scalar(select(func.count()).select_from(DietRecord)),
            "commit_audits": session.scalar(select(func.count()).select_from(AuditLog)
                                            .where(AuditLog.event_type == "meal_execution_committed")),
        }


def _first_confirmed(workspace: SessionWorkspace) -> dict:
    proposal = run_agent(initial_state(workspace.session_id, DEMO_USER_ID, QUERY))
    return run_agent(dict(proposal, first_confirmation=True))


def _confirmation_replay() -> dict:
    with _sample_workspace() as workspace:
        steps = [_snapshot("initial")]
        approved = _first_confirmed(workspace)
        steps.append(_snapshot("first_confirmation"))
        request = dict(approved, second_confirmation=True)
        first = run_agent(request)
        steps.append(_snapshot("commit"))
        replay = run_agent(request)
        steps.append(_snapshot("replay"))
        transaction_id = first.get("transaction_id")
        same_transaction = bool(transaction_id) and replay.get("transaction_id") == transaction_id
        if transaction_id:
            with get_session() as session:
                undo_transaction(session, transaction_id, workspace.session_id)
        steps.append(_snapshot("undo"))
        after_undo = run_agent(request)
        steps.append(_snapshot("replay_after_undo"))
    return {
        "scenario": "confirmation_replay",
        "steps": steps,
        "checks": {
            "expected_stock_at_each_step": [step["stock_g"] for step in steps] == [1500, 1500, 1320, 1320, 1500, 1500],
            "same_transaction_on_retry": same_transaction and replay.get("transaction_replayed") is True,
            "one_execution_record": [steps[-1][key] for key in ("transactions", "meal_plans", "diet_records", "commit_audits")] == [1, 1, 1, 1],
            "reversed_confirmation_rejected": after_undo.get("transaction_id") is None and bool(after_undo.get("error")),
        },
    }


def _mixed_unit_overdraw() -> dict:
    with _sample_workspace() as workspace:
        approved = _first_confirmed(workspace)
        steps = [_snapshot("first_confirmation")]
        denied = run_agent(dict(approved, second_confirmation=True, actual_consumption=[
            {"canonical_item_id": "chicken_breast", "amount": 800, "unit": "g"},
            {"canonical_item_id": "chicken_breast", "amount": 0.8, "unit": "kg"},
        ]))
        steps.append(_snapshot("blocked_overdraw"))
    return {
        "scenario": "mixed_unit_overdraw",
        "steps": steps,
        "checks": {
            "expected_stock_at_each_step": [step["stock_g"] for step in steps] == [1500, 1500],
            "insufficient_stock_reported": "库存不足" in (denied.get("error") or ""),
            "no_execution_records": [steps[-1][key] for key in ("transactions", "meal_plans", "diet_records", "commit_audits")] == [0, 0, 0, 0],
        },
    }


def _stale_confirmation() -> dict:
    with _sample_workspace() as workspace:
        approved = _first_confirmed(workspace)
        steps = [_snapshot("first_confirmation")]
        with get_session() as session:
            chicken = _chicken(session)
            update_inventory_item(session, workspace.session_id, DEMO_USER_ID, chicken["pantry_item_id"],
                                  quantity=1, unit=chicken["unit"], expiration_date=chicken["expiration_date"],
                                  location=chicken["location"])
        steps.append(_snapshot("stock_changed"))
        revised = run_agent(dict(approved, second_confirmation=True))
        steps.append(_snapshot("revised_plan"))
    return {
        "scenario": "stale_confirmation",
        "steps": steps,
        "checks": {
            "expected_stock_at_each_step": [step["stock_g"] for step in steps] == [1500, 1, 1],
            "new_plan_requires_confirmation": bool(revised.get("proposed_plan"))
            and revised["proposed_plan"]["plan_id"] != approved["proposed_plan"]["plan_id"]
            and revised["first_confirmation"] is None and revised["second_confirmation"] is None,
            "no_execution_records": [steps[-1][key] for key in ("transactions", "meal_plans", "diet_records", "commit_audits")] == [0, 0, 0, 0],
        },
    }


def _write_failure_retry() -> dict:
    with _sample_workspace() as workspace:
        request = dict(_first_confirmed(workspace), second_confirmation=True)
        steps = [_snapshot("first_confirmation")]
        with get_session() as session, session.begin():
            session.execute(text("CREATE TRIGGER reject_sample_diet_record AFTER INSERT ON diet_records "
                                 "BEGIN SELECT RAISE(ABORT, 'sample diet record failure'); END"))
        failed = run_agent(request)
        steps.append(_snapshot("write_failed"))
        with get_session() as session, session.begin():
            session.execute(text("DROP TRIGGER reject_sample_diet_record"))
        succeeded = run_agent(request)
        steps.append(_snapshot("retry_committed"))
    record_counts = ("transactions", "meal_plans", "diet_records", "commit_audits")
    return {
        "scenario": "write_failure_retry",
        "steps": steps,
        "checks": {
            "expected_stock_at_each_step": [step["stock_g"] for step in steps] == [1500, 1500, 1320],
            "failure_reported": failed.get("transaction_id") is None and bool(failed.get("error")),
            "all_writes_rolled_back": [steps[1][key] for key in record_counts] == [0, 0, 0, 0],
            "retry_committed_once": bool(succeeded.get("transaction_id"))
            and [steps[2][key] for key in record_counts] == [1, 1, 1, 1],
        },
    }


def run_workflow_evaluation() -> list[dict]:
    """Exercise the real graph in isolated sample databases without modifying the caller's workspace."""
    return copy_context().run(lambda: [
        _confirmation_replay(), _mixed_unit_overdraw(), _stale_confirmation(), _write_failure_retry(),
    ])


if __name__ == "__main__":
    print(json.dumps(run_workflow_evaluation(), ensure_ascii=True, indent=2))
