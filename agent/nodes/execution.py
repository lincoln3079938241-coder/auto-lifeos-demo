from __future__ import annotations

import logging

from agent.nodes.shared import update_with_audit
from database.session import get_session
from database.transactions import InventoryTransactionError, execute_confirmed_meal, get_existing_execution

LOGGER = logging.getLogger(__name__)


def _both_confirmed(state: dict) -> bool:
    return state.get("first_confirmation") is True and state.get("second_confirmation") is True


def replay_confirmed_execution(state: dict) -> dict | None:
    """Read a settled execution before inventory validation could replan a retry."""
    usages = state.get("actual_consumption")
    if not _both_confirmed(state) or not state.get("proposed_plan") or usages is None:
        return None
    try:
        with get_session() as session:
            transaction_id = get_existing_execution(
                session, state["user_id"], state["proposed_plan"], usages
            )
    except InventoryTransactionError as exc:
        return dict(state, transaction_id=None, transaction_replayed=False, execution_skipped=False, current_node="final_response",
                    error=str(exc), final_message=f"流程未执行：{exc}")
    if transaction_id is None:
        return None
    return dict(state, transaction_id=transaction_id, transaction_replayed=True, execution_skipped=False, current_node="final_response",
                error=None, final_message=f"重复确认已返回原库存事务：{transaction_id}。")


def execute_inventory_transaction(state: dict) -> dict:
    node = "execute_inventory_transaction"
    if not _both_confirmed(state):
        return update_with_audit(state, node, "确认不足，拒绝扣减", error="缺少两阶段确认",
                                 transaction_id=None)
    plan = state["proposed_plan"]
    if state.get("first_confirmed_plan_id") != plan["plan_id"]:
        return update_with_audit(state, node, "确认信息与当前方案不匹配", error="当前方案需要重新确认",
                                 transaction_id=None)
    usages = state.get("actual_consumption")
    if usages is None:
        return update_with_audit(state, node, "实际用量尚未填写", error="请先确认实际用量", transaction_id=None)
    try:
        with get_session() as session:
            transaction_id, replayed = execute_confirmed_meal(
                session, state["session_id"], state["user_id"], state["raw_query"], plan, usages
            )
    except InventoryTransactionError as exc:
        return update_with_audit(state, node, "餐单执行事务回滚", error=str(exc), transaction_id=None)
    except Exception:
        LOGGER.exception("Confirmed meal transaction failed")
        return update_with_audit(state, node, "餐单执行事务回滚",
                                 error="库存和饮食记录未能保存，请稍后重试", transaction_id=None)
    if transaction_id is None:
        return update_with_audit(state, node, "本餐未使用食材，未写入库存和饮食记录", persist=False,
                                 transaction_id=None, execution_skipped=True, error=None)
    detail = "重复确认返回原库存事务" if replayed else "库存和饮食记录已在同一事务中提交"
    return update_with_audit(state, node, detail, persist=False, transaction_id=transaction_id,
                             transaction_replayed=replayed, error=None)
