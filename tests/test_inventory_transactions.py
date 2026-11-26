from __future__ import annotations

import pytest

from database.repositories import list_inventory, list_inventory_transaction_lines
from database.seed import DEMO_USER_ID
from database.session import get_session
from database.transactions import InventoryTransactionError, execute_deduction, undo_transaction
from services.inventory_editor import update_inventory_item
from session_store import SessionWorkspace


@pytest.fixture
def workspace():
    workspace = SessionWorkspace()
    try:
        workspace.activate()
        yield workspace
    finally:
        workspace.close()


def usage(food_id: str, amount: float, unit: str = "g") -> dict:
    return {"canonical_item_id": food_id, "amount": amount, "unit": unit}


def inventory_item(food_id: str) -> dict:
    with get_session() as session:
        return next(row for row in list_inventory(session, DEMO_USER_ID)
                    if row["canonical_item_id"] == food_id)


def transaction_history() -> list[dict]:
    with get_session() as session:
        return list_inventory_transaction_lines(session, DEMO_USER_ID)


def update_unit(workspace: SessionWorkspace, food_id: str, quantity: float, unit: str) -> None:
    item = inventory_item(food_id)
    with get_session() as session:
        update_inventory_item(session, workspace.session_id, DEMO_USER_ID, item["pantry_item_id"],
                              quantity=quantity, unit=unit, expiration_date=item["expiration_date"],
                              location=item["location"])


def test_duplicate_usages_cannot_overdraw_inventory(workspace: SessionWorkspace) -> None:
    with get_session() as session:
        with pytest.raises(InventoryTransactionError, match="库存不足"):
            execute_deduction(session, DEMO_USER_ID, "plan", [
                usage("tomato", 50), usage("chicken_breast", 800), usage("chicken_breast", 0.8, "kg"),
            ])

    assert inventory_item("chicken_breast")["quantity"] == 1500
    assert inventory_item("tomato")["quantity"] == 400
    assert transaction_history() == []


def test_duplicate_usages_create_one_normalized_transaction_line(workspace: SessionWorkspace) -> None:
    with get_session() as session:
        transaction_id = execute_deduction(session, DEMO_USER_ID, "plan", [
            usage("chicken_breast", 0.1, "kg"), usage("chicken_breast", 80),
        ])

    line, = transaction_history()
    assert line["transaction_id"] == transaction_id
    assert (line["quantity_before"], line["quantity_change"], line["quantity_after"], line["unit"]) == (
        1500, -180, 1320, "g",
    )


@pytest.mark.parametrize("amount", [float("nan"), float("inf")])
def test_nonfinite_usage_is_rejected(workspace: SessionWorkspace, amount: float) -> None:
    with get_session() as session:
        with pytest.raises(InventoryTransactionError, match="有限正数"):
            execute_deduction(session, DEMO_USER_ID, "plan", [usage("chicken_breast", amount)])

    assert inventory_item("chicken_breast")["quantity"] == 1500
    assert transaction_history() == []


def test_undo_converts_historical_deduction_to_current_unit(workspace: SessionWorkspace) -> None:
    with get_session() as session:
        transaction_id = execute_deduction(session, DEMO_USER_ID, "plan", [usage("chicken_breast", 180)])
    update_unit(workspace, "chicken_breast", 1.32, "kg")

    with get_session() as session:
        undo_transaction(session, transaction_id, workspace.session_id)

    item = inventory_item("chicken_breast")
    assert (item["quantity"], item["unit"]) == (1.5, "kg")
    assert transaction_history()[0]["status"] == "reversed"


def test_incompatible_undo_leaves_all_lines_unchanged(workspace: SessionWorkspace) -> None:
    with get_session() as session:
        transaction_id = execute_deduction(session, DEMO_USER_ID, "plan", [
            usage("tomato", 50), usage("chicken_breast", 180),
        ])
    update_unit(workspace, "chicken_breast", 1, "个")

    with get_session() as session:
        with pytest.raises(InventoryTransactionError, match="撤销失败：单位不可换算"):
            undo_transaction(session, transaction_id, workspace.session_id)

    assert inventory_item("tomato")["quantity"] == 350
    assert inventory_item("chicken_breast")["quantity"] == 1
    assert {line["status"] for line in transaction_history()} == {"completed"}
