from __future__ import annotations

from datetime import date, datetime
from math import isfinite
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import AuditLog, InventoryTransaction, InventoryTransactionLine, PantryItem
from services.units import convert_amount


class InventoryTransactionError(ValueError):
    pass


def execute_deduction(session: Session, user_id: str, meal_plan_id: str, usages: list[dict]) -> str:
    """Validate each item's total usage before committing any deduction."""
    if not usages:
        raise InventoryTransactionError("没有可扣减的食材")
    if session.in_transaction():
        session.commit()
    transaction_id = str(uuid4())
    try:
        with session.begin():
            resolved: dict[str, tuple[PantryItem, float]] = {}
            for usage in usages:
                food_id = usage["canonical_item_id"]
                if food_id in resolved:
                    item, previous_usage = resolved[food_id]
                else:
                    item = session.scalar(select(PantryItem).where(PantryItem.user_id == user_id,
                                          PantryItem.canonical_food_id == food_id,
                                          PantryItem.active.is_(True)).with_for_update())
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
            tx = InventoryTransaction(id=transaction_id, user_id=user_id, meal_plan_id=meal_plan_id,
                                      transaction_type="deduction", status="completed")
            session.add(tx)
            for item, change in resolved.values():
                before = item.quantity
                item.quantity = max(0.0, round(before - change, 4))
                item.version += 1
                session.add(InventoryTransactionLine(transaction_id=transaction_id, pantry_item_id=item.id,
                            quantity_before=before, quantity_change=item.quantity - before,
                            quantity_after=item.quantity, unit=item.unit))
        return transaction_id
    except Exception:
        session.rollback()
        raise


def undo_transaction(session: Session, transaction_id: str, session_id: str = "manual") -> None:
    if session.in_transaction():
        session.commit()
    with session.begin():
        tx = session.get(InventoryTransaction, transaction_id)
        if not tx or tx.status != "completed" or tx.reversed_at:
            raise InventoryTransactionError("该库存事务不存在或已经撤销")
        lines = session.scalars(select(InventoryTransactionLine).where(
                              InventoryTransactionLine.transaction_id == transaction_id)).all()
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
                             node_name="undo_transaction", payload_json=f'{{"transaction_id": "{transaction_id}"}}'))
