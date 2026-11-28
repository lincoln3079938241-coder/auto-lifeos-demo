from __future__ import annotations

import json
from datetime import date, datetime
from math import isfinite
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from database.models import AuditLog, DietRecord, InventoryTransaction, InventoryTransactionLine, MealPlanRecord, PantryItem
from database.repositories import list_inventory, save_diet_record, save_meal_plan
from services.nutrition import estimate_actual_nutrition
from services.units import convert_amount


class InventoryTransactionError(ValueError):
    pass


def _stage_deduction(session: Session, user_id: str, meal_plan_id: str, usages: list[dict]) -> str:
    if not usages:
        raise InventoryTransactionError("没有可扣减的食材")
    resolved: dict[str, tuple[PantryItem, float]] = {}
    for usage in usages:
        food_id = usage["canonical_item_id"]
        if food_id in resolved:
            item, previous_usage = resolved[food_id]
        else:
            item = session.scalar(select(PantryItem).where(
                PantryItem.user_id == user_id,
                PantryItem.canonical_food_id == food_id,
                PantryItem.active.is_(True),
            ))
            if not item:
                raise InventoryTransactionError(f"库存中不存在: {food_id}")
            if item.expiration_date and item.expiration_date < date.today():
                raise InventoryTransactionError(f"食材已经过期: {food_id}")
            previous_usage = 0.0
        try:
            change = convert_amount(float(usage["amount"]), usage["unit"], item.unit)
        except (TypeError, ValueError) as exc:
            raise InventoryTransactionError(str(exc)) from exc
        if not isfinite(change) or change <= 0:
            raise InventoryTransactionError(f"使用量必须为有限正数: {food_id}")
        total_usage = previous_usage + change
        if item.quantity + 1e-9 < total_usage:
            raise InventoryTransactionError(f"库存不足: {food_id}")
        resolved[food_id] = (item, total_usage)

    transaction_id = str(uuid4())
    session.add(InventoryTransaction(id=transaction_id, user_id=user_id, meal_plan_id=meal_plan_id,
                                     transaction_type="deduction", status="completed"))
    for item, change in resolved.values():
        before = item.quantity
        item.quantity = max(0.0, round(before - change, 4))
        item.version += 1
        session.add(InventoryTransactionLine(transaction_id=transaction_id, pantry_item_id=item.id,
                    quantity_before=before, quantity_change=item.quantity - before,
                    quantity_after=item.quantity, unit=item.unit))
    return transaction_id


def execute_deduction(session: Session, user_id: str, meal_plan_id: str, usages: list[dict]) -> str:
    """Commit a standalone inventory adjustment after checking every item's total usage."""
    if session.in_transaction():
        session.commit()
    with session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        return _stage_deduction(session, user_id, meal_plan_id, usages)


def _usage_key(usages: list[dict]) -> list[tuple[str, str, float]]:
    return sorted((usage["canonical_item_id"], usage["unit"], float(usage["amount"])) for usage in usages)


def _used_ingredients(plan: dict, usages: list[dict]) -> list[dict]:
    planned_foods = {item["canonical_item_id"] for item in plan["ingredients"]}
    used = []
    for usage in usages:
        food_id = usage["canonical_item_id"]
        if food_id not in planned_foods:
            raise InventoryTransactionError("实际用量包含未确认的食材")
        try:
            amount = float(usage["amount"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise InventoryTransactionError(f"实际用量必须为有限非负数: {food_id}") from exc
        if not isfinite(amount) or amount < 0:
            raise InventoryTransactionError(f"实际用量必须为有限非负数: {food_id}")
        if amount > 0:
            used.append(usage)
    return used


def get_existing_execution(session: Session, user_id: str, plan: dict, usages: list[dict]) -> str | None:
    """Accept an exact replay using the execution records already in the database."""
    plan_id = plan["plan_id"]
    transactions = session.scalars(select(InventoryTransaction).where(
        InventoryTransaction.user_id == user_id,
        InventoryTransaction.meal_plan_id == plan_id,
        InventoryTransaction.transaction_type == "deduction",
    ).limit(2)).all()
    if not transactions:
        return None
    if len(transactions) != 1:
        raise InventoryTransactionError("该方案已有多条历史库存记录，请重新生成方案")
    transaction = transactions[0]
    if transaction.status != "completed" or transaction.reversed_at:
        raise InventoryTransactionError("该方案的库存更新已撤销，请重新生成方案")
    saved_plan = session.get(MealPlanRecord, plan_id)
    records = session.scalars(select(DietRecord).where(
        DietRecord.user_id == user_id,
        DietRecord.meal_plan_id == plan_id,
    ).limit(2)).all()
    if not saved_plan or saved_plan.user_id != user_id or len(records) != 1:
        raise InventoryTransactionError("该方案已有库存记录，但历史餐单不完整，请重新生成方案")
    if (json.loads(saved_plan.plan_json) != plan
            or _usage_key(json.loads(records[0].consumption_json)) != _usage_key(_used_ingredients(plan, usages))):
        raise InventoryTransactionError("该方案已使用不同的确认内容，请重新生成方案")
    return transaction.id


def execute_confirmed_meal(session: Session, session_id: str, user_id: str, query: str,
                           plan: dict, usages: list[dict]) -> tuple[str | None, bool]:
    """Commit a meal, return its prior transaction on replay, or skip an unused meal."""
    with session.begin():
        # SQLite reserves its single write lock before reading either the execution or the inventory.
        session.execute(text("BEGIN IMMEDIATE"))
        existing = get_existing_execution(session, user_id, plan, usages)
        if existing is not None:
            return existing, True
        plan_id = plan["plan_id"]
        saved_plan = session.get(MealPlanRecord, plan_id)
        if saved_plan and saved_plan.user_id != user_id:
            raise InventoryTransactionError("该方案不属于当前用户")
        used = _used_ingredients(plan, usages)
        if not used:
            return None, False
        save_meal_plan(session, user_id, query, plan_id, json.dumps(plan, ensure_ascii=False),
                       status="executed", commit=False)
        session.flush()
        transaction_id = _stage_deduction(session, user_id, plan_id, used)
        nutrition = estimate_actual_nutrition(used, list_inventory(session, user_id))
        save_diet_record(session, user_id, plan_id, used, nutrition, commit=False)
        session.add(AuditLog(session_id=session_id, user_id=user_id, event_type="meal_execution_committed",
                             node_name="execute_inventory_transaction",
                             payload_json=json.dumps({"plan_id": plan_id, "transaction_id": transaction_id})))
        return transaction_id, False


def undo_transaction(session: Session, transaction_id: str, session_id: str = "manual") -> None:
    if session.in_transaction():
        session.commit()
    with session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        tx = session.get(InventoryTransaction, transaction_id)
        if not tx or tx.status != "completed" or tx.reversed_at:
            raise InventoryTransactionError("该库存事务不存在或已经撤销")
        lines = session.scalars(select(InventoryTransactionLine).where(
            InventoryTransactionLine.transaction_id == transaction_id,
        )).all()
        for line in lines:
            item = session.get(PantryItem, line.pantry_item_id)
            if not item:
                raise InventoryTransactionError("撤销失败：库存行不存在")
            try:
                restored_amount = convert_amount(-line.quantity_change, line.unit, item.unit)
            except ValueError as exc:
                raise InventoryTransactionError(f"撤销失败：{exc}") from exc
            item.quantity = round(item.quantity + restored_amount, 4)
            item.version += 1
        tx.status = "reversed"
        tx.reversed_at = datetime.utcnow()
        session.add(AuditLog(session_id=session_id, user_id=tx.user_id, event_type="inventory_undo",
                             node_name="undo_transaction", payload_json=json.dumps({"transaction_id": transaction_id})))
