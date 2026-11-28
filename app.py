from __future__ import annotations

import logging
import sys
from pathlib import Path
from uuid import uuid4

import pandas as pd
import streamlit as st


PUBLIC_ROOT = Path(__file__).resolve().parent
if str(PUBLIC_ROOT) not in sys.path:
    sys.path.insert(0, str(PUBLIC_ROOT))

from agent.graph import run_agent
from agent.state import initial_state
from database.repositories import (
    get_actual_nutrition,
    latest_executable_transaction,
    list_inventory,
    list_inventory_audit,
    list_inventory_transaction_lines,
    list_knowledge,
)
from database.seed import ALIASES, DEMO_USER_ID, FOODS
from database.session import get_session
from database.transactions import InventoryTransactionError, undo_transaction
from rag.retriever import retrieve
from services.experiments import run_workflow_evaluation
from services.inventory_editor import (
    ExistingInventoryItem,
    InventoryInputError,
    add_inventory_item,
    inventory_status,
    restore_baseline_inventory,
    soft_delete_inventory_item,
    update_inventory_item,
)
from services.recipes import catalog_counts as recipe_catalog_counts
from services.units import convert_amount
from session_store import SessionWorkspace


LOGGER = logging.getLogger("auto_lifeos.public_demo")

st.set_page_config(
    page_title="今天吃什么？· Auto-LifeOS",
    page_icon="🥗",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
      .block-container {max-width: 980px; padding-top: 1.4rem; padding-bottom: 3rem;}
      [data-testid="stMetric"] {background:#fff; border:1px solid #e2ebe5; border-radius:14px; padding:.9rem;}
      [data-testid="stDataFrame"] {border:1px solid #e2ebe5; border-radius:12px; overflow:hidden;}
      [data-testid="stButton"] button {min-height:44px; border-radius:10px;}
      .hero {padding:.4rem 0 .2rem;}
      .hero h1 {font-size:clamp(2rem,5vw,3.15rem); line-height:1.15; margin:.2rem 0 .75rem; color:#173d27;}
      .hero p {font-size:1.08rem; line-height:1.75; color:#5e6e64; max-width:760px; margin:0;}
      .badge-row {display:flex; flex-wrap:wrap; gap:8px; margin:1rem 0 1.35rem;}
      .badge {display:inline-flex; align-items:center; padding:5px 11px; border-radius:999px;
        background:#edf7f0; border:1px solid #d4e8da; color:#2d6340; font-size:.82rem; font-weight:650;}
      .product-grid {display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; margin:1rem 0 1.2rem;}
      .product-card {border:1px solid #dfe8e2; border-radius:14px; padding:14px 15px; background:#fbfdfb;}
      .product-card .eyebrow {font-size:.72rem; font-weight:780; letter-spacing:.09em; color:#4f8a63; margin-bottom:.45rem;}
      .product-card strong {display:block; color:#20392a; font-size:1rem; margin-bottom:.35rem;}
      .product-card p {font-size:.88rem; line-height:1.65; color:#657269; margin:0;}
      .workflow-line {padding:12px 14px; border:1px solid #dfe8e2; border-radius:12px; background:#f6faf7;
        color:#355743; line-height:1.8; font-size:.9rem; margin:.8rem 0 1.2rem;}
      .recruiter-note {border:1px solid #efd39d; border-left:4px solid #d69b2d; border-radius:12px;
        padding:12px 14px; background:#fffaf0; color:#694c18; margin:.8rem 0 1.25rem;}
      .progress-grid {display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin:1rem 0 1.4rem;}
      .progress-item {border:1px solid #e2e9e4; border-radius:12px; padding:10px 12px; background:#fafcfb;}
      .progress-item .number {font-size:.72rem; letter-spacing:.08em; color:#87928b;}
      .progress-item .label {font-size:.92rem; color:#6b776f; margin-top:3px;}
      .progress-item.done {background:#f0f8f2; border-color:#cfe6d5;}
      .progress-item.done .label {color:#28663c; font-weight:700;}
      .progress-item.current {background:#fff8eb; border-color:#efd39d; box-shadow:0 0 0 2px rgba(216,160,55,.08);}
      .progress-item.current .label {color:#8a5800; font-weight:750;}
      .compact-note {background:#f6f9f7; border-left:3px solid #8dbb9a; padding:10px 12px;
        border-radius:0 10px 10px 0; color:#53645a; font-size:.9rem; margin:.7rem 0 1rem;}
      .food-title {font-size:1.02rem; font-weight:750; color:#263c2e; margin-bottom:.3rem;}
      .food-meta {color:#66746b; font-size:.9rem; line-height:1.65;}
      .inventory-name {font-size:1.05rem; font-weight:760; color:#263c2e;}
      .inventory-status {display:inline-block; margin:.2rem 0 .6rem; padding:3px 9px; border-radius:999px;
        background:#f1f6f2; color:#45634f; font-size:.78rem; font-weight:700;}
      .section-kicker {font-size:.78rem; font-weight:750; letter-spacing:.08em; color:#4f8a63; margin-bottom:.35rem;}
      .footer-note {color:#7c8881; font-size:.78rem; text-align:center; margin-top:1.5rem;}
      @media (max-width: 640px) {
        .block-container {padding:1rem 1rem 2.5rem;}
        .hero h1 {font-size:2rem;}
        .hero p {font-size:.98rem; line-height:1.65;}
        .product-grid {grid-template-columns:1fr;}
        .progress-grid {grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px;}
        .progress-item {padding:9px 10px;}
        [data-testid="stHorizontalBlock"] {gap:.65rem;}
      }
    </style>
    """,
    unsafe_allow_html=True,
)


SAMPLE_QUERIES = {
    "高蛋白低脂晚餐": "今晚想吃高蛋白、低脂、30分钟以内可以完成的食物。",
    "简单营养早餐": "请推荐一份简单营养早餐。",
    "快手家常菜": "请推荐一道30分钟以内可以完成的快手家常菜。",
    "根据快过期食材推荐": "请优先使用快过期的食材推荐一份饭菜。",
    "素食方案": "我今天想吃素食，请推荐一份30分钟以内的方案。",
    "只使用现有食材": "请只使用当前演示库存推荐一份饭菜。",
}

NODE_LABELS = {
    "intent_router": "理解你的需求",
    "load_user_profile": "查看演示饮食习惯",
    "retrieve_private_knowledge": "查找相关偏好",
    "load_inventory": "查看现有演示食材",
    "normalize_entities": "整理时间和食材要求",
    "deterministic_guard": "排除不能使用的食材",
    "generate_plan": "生成推荐方案",
    "validate_plan": "检查方案是否可用",
    "plan_revision": "重新寻找合适方案",
    "wait_first_confirmation": "等待你确认方案",
    "collect_actual_consumption": "记录实际使用量",
    "wait_second_confirmation": "等待你确认实际用量",
    "execute_inventory_transaction": "提交库存更新和使用记录",
    "fallback_handler": "换用备用推荐方式",
    "inventory_query_response": "整理演示库存",
    "final_response": "完成本次操作",
}


def workspace() -> SessionWorkspace:
    if "_workspace" not in st.session_state:
        st.session_state._workspace = SessionWorkspace()
    current: SessionWorkspace = st.session_state._workspace
    current.activate()
    return current


CURRENT_WORKSPACE = workspace()
st.session_state.setdefault("meal_query", "")
st.session_state.setdefault("agent_state", None)
st.session_state.setdefault("completion_undone", False)


def reset_current_session() -> None:
    CURRENT_WORKSPACE.reset()
    for key in list(st.session_state.keys()):
        if key != "_workspace":
            del st.session_state[key]


def clear_flow(clear_query: bool = False) -> None:
    st.session_state.agent_state = None
    st.session_state.completion_undone = False
    if clear_query:
        st.session_state.meal_query = ""
    for key in list(st.session_state.keys()):
        if key.startswith("actual_use_"):
            del st.session_state[key]


def go_to_inventory() -> None:
    st.session_state.page_nav = "演示库存"


def compact_boundaries() -> None:
    st.markdown(
        '<div class="badge-row"><span class="badge">无需登录</span>'
        '<span class="badge">使用虚拟演示数据</span><span class="badge">不构成医疗建议</span></div>',
        unsafe_allow_html=True,
    )


def secondary_header(title: str, subtitle: str) -> None:
    st.title(title)
    st.caption(subtitle)
    compact_boundaries()


def help_panel() -> None:
    with st.expander("第一次使用？点击查看说明"):
        st.markdown(
            "1. 输入想吃什么。\n"
            "2. 点击“帮我推荐”。\n"
            "3. 查看并确认方案。\n"
            "4. 修改并确认实际使用量。\n"
            "5. 查看库存变化，需要时可以撤销。"
        )
        st.caption(
            "第一次打开可能需要等待一会儿；无需注册和 API Key；所有数据均为虚拟演示数据；"
            "数据可能在页面关闭或服务重启后恢复；内容不构成医疗诊断或治疗建议。"
        )


def flow_stage(state: dict | None) -> int:
    if not state or not state.get("proposed_plan"):
        return 1
    if state.get("first_confirmation") is not True:
        return 2
    if not (state.get("transaction_id") or state.get("execution_skipped")):
        return 3
    return 4


def flow_steps(state: dict | None) -> None:
    current = flow_stage(state)
    steps = ["说出需求", "查看推荐", "确认用量", "更新库存"]
    if state and state.get("execution_skipped"):
        steps[-1] = "本餐未执行"
    cards = []
    for index, label in enumerate(steps, 1):
        css = "done" if index < current or (current == 4 and index == 4) else "current" if index == current else ""
        status = "已完成" if css == "done" else "当前" if css == "current" else "待进行"
        cards.append(
            f'<div class="progress-item {css}"><div class="number">{index:02d} · {status}</div>'
            f'<div class="label">{label}</div></div>'
        )
    st.markdown('<div class="progress-grid">' + "".join(cards) + "</div>", unsafe_allow_html=True)


def run_current_agent(**updates: object) -> None:
    state = st.session_state.get("agent_state")
    if not state:
        return
    state.update(updates)
    st.session_state.agent_state = run_agent(state)


def inventory_change_rows(state: dict, usages: list[dict] | None = None) -> list[dict]:
    plan = state.get("proposed_plan") or {}
    by_id = {item["canonical_item_id"]: item for item in plan.get("ingredients", [])}
    rows: list[dict] = []
    actual = usages if usages is not None else state.get("actual_consumption")
    for usage in actual or []:
        ingredient = by_id.get(usage["canonical_item_id"])
        amount = float(usage["amount"])
        if not ingredient or amount == 0:
            continue
        before = float(ingredient["available_amount"])
        unit = ingredient["inventory_unit"]
        used = convert_amount(amount, usage["unit"], unit)
        rows.append(
            {
                "食材": ingredient["display_name"],
                "更新前数量": round(before, 2),
                "本次使用": round(used, 2),
                "更新后数量": round(before - used, 2),
                "单位": unit,
            }
        )
    return rows


def recommendation_card(state: dict) -> None:
    plan = state["proposed_plan"]
    with st.container(border=True):
        st.markdown('<div class="section-kicker">为你找到一份容易执行的方案</div>', unsafe_allow_html=True)
        st.header(plan["title"])
        st.write(plan["description"])
        st.caption(f"适合：{plan['meal_type']} · 难度：{plan['difficulty']} · {plan['servings']} 人份")
        metrics = st.columns(3)
        metrics[0].metric("预计完成时间", f"{plan['estimated_minutes']} 分钟")
        metrics[1].metric("方案预计热量", f"{plan['calories_kcal']} kcal")
        metrics[2].metric("方案预计蛋白质", f"{plan['protein_g']} g")

        st.markdown("#### 需要准备")
        ingredient_rows = [
            {"食材": item["display_name"], "需要数量": item["amount"], "单位": item["unit"]}
            for item in plan["ingredients"]
        ]
        st.dataframe(pd.DataFrame(ingredient_rows), use_container_width=True, hide_index=True)

        left, right = st.columns(2)
        with left:
            st.markdown("#### 为什么推荐")
            for reason in plan["reasons"]:
                st.markdown(f"- {reason}")
        with right:
            st.markdown("#### 简单做法")
            for index, step in enumerate(plan["steps"], 1):
                st.markdown(f"{index}. {step}")
        if plan.get("warnings"):
            st.markdown("#### 注意事项")
            st.info("；".join(plan["warnings"]))
        if plan.get("substitutions"):
            st.markdown("#### 替换说明")
            for note in plan["substitutions"]:
                st.write(note)
        if plan.get("missing_ingredients"):
            st.markdown("#### 缺少食材提示")
            for note in plan["missing_ingredients"]:
                st.caption(note)

    with st.expander("查看详细技术信息"):
        st.write("生成方式：Mock Provider（本地规则模拟，不需要 API Key）")
        st.write("结构化计划已经过库存、过敏原、过期食材、单位和营养范围检查。")
        st.caption(f"Plan ID：{plan['plan_id']}")
        evidence = {row["id"]: row for row in state.get("retrieved_context", [])}
        selected = [evidence[item_id] for item_id in plan.get("retrieved_evidence_ids", []) if item_id in evidence]
        if selected:
            st.dataframe(
                pd.DataFrame(selected)[["title", "source_type", "score"]].rename(
                    columns={"title": "推荐参考信息", "source_type": "来源类型", "score": "相关度"}
                ),
                use_container_width=True,
                hide_index=True,
            )


def actual_usage_editor(state: dict) -> list[dict]:
    plan = state["proposed_plan"]
    actual = state.get("actual_consumption")
    existing = {item["canonical_item_id"]: item for item in (actual or [])}
    usages: list[dict] = []
    preview_rows: list[dict] = []
    for ingredient in plan["ingredients"]:
        food_id = ingredient["canonical_item_id"]
        unit = ingredient["unit"]
        inventory_unit = ingredient["inventory_unit"]
        inventory_amount = float(ingredient["available_amount"])
        max_amount = convert_amount(inventory_amount, inventory_unit, unit)
        if previous := existing.get(food_id):
            default_amount = convert_amount(float(previous["amount"]), previous["unit"], unit)
        else:
            default_amount = float(ingredient["amount"]) if actual is None else 0.0
        key = f"actual_use_{plan['plan_id']}_{food_id}"
        with st.container(border=True):
            st.markdown(f'<div class="food-title">{ingredient["display_name"]}</div>', unsafe_allow_html=True)
            st.markdown(
                f'<div class="food-meta">原有库存：{ingredient["available_amount"]} {ingredient["inventory_unit"]}<br>'
                f'计划使用：{ingredient["amount"]} {unit}</div>',
                unsafe_allow_html=True,
            )
            amount = st.number_input(
                f"实际使用（{unit}）",
                min_value=0.0,
                max_value=max_amount,
                value=min(default_amount, max_amount),
                step=1.0,
                key=key,
            )
            used = convert_amount(float(amount), unit, inventory_unit)
            remaining = inventory_amount - used
            st.caption(f"使用后剩余：{round(remaining, 2)} {inventory_unit}")
        usages.append({"canonical_item_id": food_id, "amount": float(amount), "unit": unit})
        preview_rows.append(
            {
                "食材": ingredient["display_name"],
                "原有库存": inventory_amount,
                "计划使用": convert_amount(float(ingredient["amount"]), unit, inventory_unit),
                "实际使用": used,
                "使用后剩余": round(remaining, 2),
                "单位": inventory_unit,
            }
        )
    st.markdown("#### 确认后的变化")
    st.dataframe(pd.DataFrame(preview_rows), use_container_width=True, hide_index=True)
    return usages


def render_actual_nutrition(state: dict) -> None:
    plan_id = (state.get("proposed_plan") or {}).get("plan_id")
    if not plan_id or not state.get("transaction_id"):
        return
    with get_session() as session:
        nutrition = get_actual_nutrition(session, DEMO_USER_ID, plan_id)
    st.markdown("### 按实际用量估算")
    if nutrition is None:
        st.caption("此记录尚未保存按实际用量计算的营养估算。")
        return
    missing = set(nutrition["unestimated_food_ids"])
    used = {item["canonical_item_id"] for item in state["actual_consumption"] if float(item["amount"]) > 0}
    if used <= missing:
        st.caption("本次使用的食材缺少样例营养数据，暂无营养估算。")
        return
    metrics = st.columns(4)
    for column, name, key, unit in zip(
        metrics,
        ("热量估算", "蛋白质估算", "碳水估算", "脂肪估算"),
        ("calories_kcal", "protein_g", "carbs_g", "fat_g"),
        ("kcal", "g", "g", "g"),
    ):
        column.metric(name, f"{nutrition[key]} {unit}")
    if missing:
        st.caption(f"{len(missing)} 种食材缺少样例营养数据，估算只计入有数据的食材。")
    else:
        st.caption("估算基于演示营养数据。")


def undo_latest_update() -> bool:
    with get_session() as session:
        transaction = latest_executable_transaction(session, DEMO_USER_ID)
        if transaction is None:
            return False
        undo_transaction(session, transaction.id, CURRENT_WORKSPACE.session_id)
    st.session_state.completion_undone = True
    return True


def reset_controls(key_prefix: str) -> None:
    st.divider()
    with st.expander("演示设置"):
        st.caption("如果页面状态混乱，可以只恢复当前浏览会话的虚拟演示数据，不会影响其他访问者。")
        if st.button("恢复当前演示数据", key=f"{key_prefix}_reset", use_container_width=True):
            reset_current_session()
            st.rerun()


def start_page() -> None:
    st.markdown(
        '<div class="hero"><h1>今天吃什么？让智能助手把建议变成可执行计划</h1>'
        '<p>输入时间、口味或饮食要求，系统会结合演示库存生成方案，并在两次明确确认后更新库存。'
        '公开版无需登录或私密 Key，默认使用可复现的 Mock 演示模式。</p></div>',
        unsafe_allow_html=True,
    )
    compact_boundaries()
    st.markdown(
        """
        <div class="product-grid">
          <div class="product-card">
            <div class="eyebrow">用户痛点</div>
            <strong>建议与家中食材脱节</strong>
            <p>临时决定吃什么时，用户还要自行核对库存、过期状态、忌口和实际用量。</p>
          </div>
          <div class="product-card">
            <div class="eyebrow">产品目标</div>
            <strong>把需求转成可校验计划</strong>
            <p>让自然语言需求经过检索、库存与饮食规则校验，再进入可确认的执行流程。</p>
          </div>
          <div class="product-card">
            <div class="eyebrow">核心价值</div>
            <strong>可控、可追踪、可回退</strong>
            <p>模型或 Mock 只负责提出方案；规则、双确认和事务机制控制副作用。</p>
          </div>
        </div>
        <div class="workflow-line"><b>主要流程：</b>
        用户需求输入 → 意图理解 → 检索和方案生成 → 库存及饮食规则校验 → 用户确认
        → 库存事务更新 → 结果追踪与异常回退</div>
        <div class="recruiter-note"><b>3 分钟建议体验：</b>
        先点“高蛋白低脂晚餐”观察需求与规则校验；确认方案后修改实际用量，体验双阶段确认；
        完成库存更新后查看记录并撤销，验证事务与回退。</div>
        """,
        unsafe_allow_html=True,
    )
    help_panel()

    state = st.session_state.get("agent_state")
    flow_steps(state)

    if not state:
        if notice := st.session_state.pop("flow_notice", None):
            st.info(notice)
        st.markdown("### 你今天想吃什么？")
        st.caption("可以告诉我时间、口味或饮食要求，例如“高蛋白、少油、30分钟以内”。")
        examples = list(SAMPLE_QUERIES.items())
        for row_start in range(0, len(examples), 3):
            example_columns = st.columns(3)
            for column, (label, query) in zip(example_columns, examples[row_start:row_start + 3]):
                if column.button(label, key=f"example_{label}", use_container_width=True):
                    st.session_state.meal_query = query
                    st.rerun()
        query = st.text_area(
            "你的想法",
            key="meal_query",
            placeholder="例如：今晚想吃高蛋白、低脂、30分钟以内可以完成的食物。",
            height=110,
            label_visibility="collapsed",
        )
        st.button(
            "先调整演示库存",
            key="open_inventory_from_start",
            on_click=go_to_inventory,
            use_container_width=True,
        )
        if st.button("帮我推荐", type="primary", disabled=not query.strip(), use_container_width=True):
            try:
                with st.spinner("正在查看饮食习惯和现有食材，请稍等……"):
                    st.session_state.agent_state = run_agent(
                        initial_state(CURRENT_WORKSPACE.session_id, DEMO_USER_ID, query.strip())
                    )
                st.session_state.completion_undone = False
                st.rerun()
            except Exception:
                LOGGER.exception("Recommendation generation failed")
                st.error("暂时没有找到合适的方案，请换一种说法再试。")

    elif state.get("error") and not state.get("proposed_plan"):
        st.error("暂时没有找到合适的方案。可以换一种说法，或检查当前演示库存后再试。")
        if st.button("重新输入", type="primary", use_container_width=True):
            clear_flow()
            st.rerun()

    elif state.get("proposed_plan") and state.get("first_confirmation") is not True:
        if reason := state.get("confirmation_reset_reason"):
            st.warning(reason)
        recommendation_card(state)
        st.markdown('<div class="compact-note">确认方案不会立即修改库存，下一步还会让你确认实际使用量。</div>', unsafe_allow_html=True)
        confirm, replace = st.columns(2)
        if confirm.button("这个方案可以", type="primary", use_container_width=True):
            try:
                run_current_agent(first_confirmation=True)
                st.rerun()
            except Exception:
                LOGGER.exception("First confirmation failed")
                st.error("页面暂时出现问题，请恢复当前演示数据后重试。")
        if replace.button("换一个方案", use_container_width=True):
            clear_flow()
            st.session_state.flow_notice = "可以修改刚才的要求，或者选择另一个示例。演示库存没有变化。"
            st.rerun()

    elif state.get("execution_skipped"):
        st.success(state["final_message"])
        if st.button("再推荐一份", type="primary", use_container_width=True):
            clear_flow(clear_query=True)
            st.rerun()

    elif state.get("first_confirmation") is True and not state.get("transaction_id"):
        st.header("实际用了多少食材？")
        st.write("你可以按照实际情况修改数量。只有下一步再次确认后，演示库存才会更新。")
        st.caption("本次未使用的食材可以填 0。所有用量为 0 时，本餐库存和饮食记录保持原样。")
        if error := state.get("error"):
            st.warning(f"库存未更新。{error}")
        usages = actual_usage_editor(state)
        st.markdown(
            '<div class="compact-note"><b>这是第二次确认。</b>点击后才会更新当前会话的演示库存。</div>',
            unsafe_allow_html=True,
        )
        update, back = st.columns(2)
        if update.button("确认并更新演示库存", type="primary", disabled=not usages, use_container_width=True):
            try:
                run_current_agent(actual_consumption=usages, second_confirmation=True)
                st.rerun()
            except Exception:
                LOGGER.exception("Inventory update failed")
                st.error("演示库存暂时无法更新，请检查实际使用量后重试。")
        if back.button("返回修改方案", use_container_width=True):
            clear_flow()
            st.session_state.flow_notice = "已返回需求输入，演示库存没有变化。"
            st.rerun()

    else:
        if st.session_state.get("completion_undone"):
            st.success("已撤销，本次使用的食材已经恢复。")
            st.caption("撤销恢复演示库存，原用量和估算保留供追溯。")
            st.dataframe(pd.DataFrame(inventory_change_rows(state)), use_container_width=True, hide_index=True)
            if st.button("再推荐一份", type="primary", use_container_width=True):
                clear_flow(clear_query=True)
                st.rerun()
        else:
            st.success("已完成，本次演示库存已更新")
            st.markdown("### 本次食材变化")
            st.dataframe(pd.DataFrame(inventory_change_rows(state)), use_container_width=True, hide_index=True)
            render_actual_nutrition(state)
            undo, restart = st.columns(2)
            if undo.button("撤销本次更新", type="primary", use_container_width=True):
                try:
                    if undo_latest_update():
                        st.rerun()
                    else:
                        st.info("本次更新已经撤销，无需重复操作。")
                except InventoryTransactionError as exc:
                    st.warning(str(exc))
                except Exception:
                    LOGGER.exception("Undo failed")
                    st.error("暂时无法撤销，请稍后重试。")
            if restart.button("再推荐一份", use_container_width=True):
                clear_flow(clear_query=True)
                st.rerun()

    reset_controls("start")


def inventory_page() -> None:
    secondary_header(
        "演示库存",
        "这里是当前可用于推荐的演示食材。你可以添加、修改或删除食材，智能助手会根据修改后的库存重新推荐。",
    )
    with get_session() as session:
        inventory = list_inventory(session, DEMO_USER_ID)

    statuses = [inventory_status(item) for item in inventory]
    expired_count = statuses.count("已过期")
    near_expiry = statuses.count("即将过期")
    metrics = st.columns(3)
    metrics[0].metric("可以使用", len(inventory) - expired_count)
    metrics[1].metric("即将到期", near_expiry)
    metrics[2].metric("不能使用", expired_count)

    if notice := st.session_state.pop("inventory_notice", None):
        st.success(notice)
    if error := st.session_state.pop("inventory_error", None):
        st.error(error)

    with st.expander("添加食材"):
        with st.form("add_inventory_form", clear_on_submit=False):
            name = st.text_input("食材名称", placeholder="例如：豆腐或西红柿")
            quantity = st.text_input("当前数量", placeholder="例如：500")
            unit = st.selectbox("单位", ["g", "kg", "ml", "l", "个"])
            expiration = st.text_input("保质期", placeholder="YYYY-MM-DD，可留空")
            location = st.text_input("存放位置", value="冷藏")
            submitted = st.form_submit_button("添加食材", type="primary", use_container_width=True)
        if submitted:
            try:
                with get_session() as session:
                    result = add_inventory_item(
                        session,
                        CURRENT_WORKSPACE.session_id,
                        DEMO_USER_ID,
                        name=name,
                        quantity=quantity,
                        unit=unit,
                        expiration_date=expiration,
                        location=location,
                        request_id=str(uuid4()),
                    )
                clear_flow()
                st.session_state.inventory_notice = (
                    "该食材已加入演示库存，但当前菜谱库暂无对应方案。营养数据暂缺。"
                    if result["is_custom"]
                    else f"已添加{result['canonical_name']}。"
                )
                st.rerun()
            except ExistingInventoryItem as exc:
                st.session_state.pending_inventory_merge = {
                    "canonical_name": exc.canonical_name,
                    "name": name,
                    "quantity": quantity,
                    "unit": unit,
                    "expiration_date": expiration,
                    "location": location,
                }
                st.rerun()
            except InventoryInputError as exc:
                st.error(str(exc))
            except Exception:
                LOGGER.exception("Inventory add failed")
                st.error("暂时无法添加食材，请检查填写内容后重试。")

    pending_merge = st.session_state.get("pending_inventory_merge")
    if pending_merge:
        with st.container(border=True):
            st.warning(
                f"库存中已经存在{pending_merge['canonical_name']}，是否将本次数量增加到现有库存？"
            )
            merge, cancel_merge = st.columns(2)
            if merge.button("合并数量", type="primary", use_container_width=True):
                try:
                    with get_session() as session:
                        result = add_inventory_item(
                            session,
                            CURRENT_WORKSPACE.session_id,
                            DEMO_USER_ID,
                            **{key: pending_merge[key] for key in (
                                "name", "quantity", "unit", "expiration_date", "location"
                            )},
                            merge_existing=True,
                            request_id=str(uuid4()),
                        )
                    del st.session_state.pending_inventory_merge
                    clear_flow()
                    st.session_state.inventory_notice = (
                        f"已合并{result['canonical_name']}，当前数量为 {result['quantity']} {result['unit']}。"
                    )
                    st.rerun()
                except InventoryInputError as exc:
                    st.error(str(exc))
            if cancel_merge.button("取消添加", use_container_width=True):
                del st.session_state.pending_inventory_merge
                st.rerun()

    search = st.text_input("搜索食材", placeholder="输入食材名称", key="inventory_search")
    visible_inventory = [
        item for item in inventory if not search.strip() or search.strip().lower() in item["canonical_name"].lower()
    ]
    st.caption(f"当前显示 {len(visible_inventory)} 项，共 {len(inventory)} 项。所有修改只属于当前浏览会话。")

    if not visible_inventory:
        st.info("没有找到匹配的食材。可以换一个关键词，或添加新食材。")

    for item in visible_inventory:
        item_id = item["pantry_item_id"]
        with st.container(border=True):
            st.markdown(f'<div class="inventory-name">{item["canonical_name"]}</div>', unsafe_allow_html=True)
            st.markdown(
                f'<span class="inventory-status">{inventory_status(item)}</span>',
                unsafe_allow_html=True,
            )
            expiry_text = item["expiration_date"].isoformat() if item["expiration_date"] else "未设置"
            st.caption(
                f"当前数量：{item['quantity']} {item['unit']} · 保质期：{expiry_text} · 存放位置：{item['location']}"
            )
            if item.get("pantry_staple"):
                st.caption("基础调味料：只做简单库存检查，不作为主要营养来源。")
            edit, delete = st.columns(2)
            if edit.button("修改", key=f"edit_inventory_{item_id}", use_container_width=True):
                st.session_state.editing_inventory_id = item_id
                st.session_state.pop("deleting_inventory_id", None)
                st.rerun()
            if delete.button("删除", key=f"delete_inventory_{item_id}", use_container_width=True):
                st.session_state.deleting_inventory_id = item_id
                st.session_state.pop("editing_inventory_id", None)
                st.rerun()

            if st.session_state.get("editing_inventory_id") == item_id:
                with st.form(f"edit_inventory_form_{item_id}"):
                    edit_quantity = st.text_input("当前数量", value=str(item["quantity"]), key=f"quantity_{item_id}")
                    units = ["g", "kg", "ml", "l", "个"]
                    unit_index = units.index(item["unit"]) if item["unit"] in units else 0
                    edit_unit = st.selectbox("单位", units, index=unit_index, key=f"unit_{item_id}")
                    edit_expiration = st.text_input(
                        "保质期", value=item["expiration_date"].isoformat() if item["expiration_date"] else "",
                        placeholder="YYYY-MM-DD，可留空", key=f"expiration_{item_id}"
                    )
                    edit_location = st.text_input("存放位置", value=item["location"], key=f"location_{item_id}")
                    save = st.form_submit_button("保存修改", type="primary", use_container_width=True)
                if save:
                    try:
                        with get_session() as session:
                            update_inventory_item(
                                session,
                                CURRENT_WORKSPACE.session_id,
                                DEMO_USER_ID,
                                item_id,
                                quantity=edit_quantity,
                                unit=edit_unit,
                                expiration_date=edit_expiration,
                                location=edit_location,
                                request_id=str(uuid4()),
                            )
                        del st.session_state.editing_inventory_id
                        clear_flow()
                        st.session_state.inventory_notice = f"已保存{item['canonical_name']}的修改。"
                        st.rerun()
                    except InventoryInputError as exc:
                        st.error(str(exc))
                    except Exception:
                        LOGGER.exception("Inventory update failed")
                        st.error("暂时无法保存修改，请检查填写内容后重试。")
                if st.button("取消", key=f"cancel_edit_{item_id}", use_container_width=True):
                    del st.session_state.editing_inventory_id
                    st.rerun()

            if st.session_state.get("deleting_inventory_id") == item_id:
                st.warning("确定从当前演示库存中删除这个食材吗？之前的使用记录仍会保留。")
                confirm_delete, cancel_delete = st.columns(2)
                if confirm_delete.button("确认删除", type="primary", key=f"confirm_delete_{item_id}", use_container_width=True):
                    try:
                        with get_session() as session:
                            soft_delete_inventory_item(
                                session, CURRENT_WORKSPACE.session_id, DEMO_USER_ID, item_id,
                                request_id=str(uuid4()),
                            )
                        del st.session_state.deleting_inventory_id
                        clear_flow()
                        st.session_state.inventory_notice = f"已删除{item['canonical_name']}，之前的使用记录仍然保留。"
                        st.rerun()
                    except InventoryInputError as exc:
                        st.error(str(exc))
                    except Exception:
                        LOGGER.exception("Inventory delete failed")
                        st.error("暂时无法删除这个食材，请稍后重试。")
                if cancel_delete.button("取消", key=f"cancel_delete_{item_id}", use_container_width=True):
                    del st.session_state.deleting_inventory_id
                    st.rerun()

    st.divider()
    with st.expander("恢复初始演示库存"):
        st.caption("只恢复当前浏览会话的 20 项基础演示库存，不影响其他访问者。")
        if st.button("恢复初始演示库存", key="restore_baseline_inventory", use_container_width=True):
            try:
                with get_session() as session:
                    restore_baseline_inventory(
                        session, CURRENT_WORKSPACE.session_id, DEMO_USER_ID, request_id=str(uuid4())
                    )
                clear_flow(clear_query=True)
                st.session_state.inventory_notice = "已恢复当前会话的初始演示库存。"
                st.rerun()
            except InventoryInputError as exc:
                st.error(str(exc))
            except Exception:
                LOGGER.exception("Inventory baseline restore failed")
                st.error("暂时无法恢复初始库存，请稍后重试。")


def records_page() -> None:
    secondary_header("使用记录", "查看当前浏览会话更新过哪些演示食材，并在需要时撤销最近一次更新。")
    st.caption("撤销恢复演示库存，原用量和估算保留供追溯。")
    with get_session() as session:
        transactions = list_inventory_transaction_lines(session, DEMO_USER_ID)
        latest = latest_executable_transaction(session, DEMO_USER_ID)
        inventory_edits = list_inventory_audit(session, CURRENT_WORKSPACE.session_id)

    if not transactions:
        st.info("完成一次饮食推荐并更新演示库存后，这里会显示食材变化。")
    else:
        frame = pd.DataFrame(transactions).rename(
            columns={
                "status": "状态",
                "created_at": "更新时间",
                "canonical_name": "食材",
                "quantity_before": "更新前",
                "quantity_change": "变化量",
                "quantity_after": "更新后",
                "unit": "单位",
            }
        )
        frame["状态"] = frame["状态"].map({"completed": "已更新", "reversed": "已撤销"}).fillna(frame["状态"])
        st.dataframe(
            frame[["更新时间", "食材", "更新前", "变化量", "更新后", "单位", "状态"]],
            use_container_width=True,
            hide_index=True,
        )
        if latest and st.button("撤销最近一次更新", type="primary", use_container_width=True):
            try:
                with get_session() as session:
                    undo_transaction(session, latest.id, CURRENT_WORKSPACE.session_id)
                st.session_state.completion_undone = True
                st.success("已撤销，本次使用的食材已经恢复。")
                st.rerun()
            except InventoryTransactionError as exc:
                st.warning(str(exc))
            except Exception:
                LOGGER.exception("Record-page undo failed")
                st.error("暂时无法撤销，请稍后重试。")
    with st.expander("库存编辑记录"):
        if not inventory_edits:
            st.caption("新增、修改、删除或恢复库存后，这里会保留当前会话的审计记录。")
        else:
            labels = {
                "inventory_edit_add": "添加食材",
                "inventory_edit_merge": "合并数量",
                "inventory_edit_restore": "重新启用食材",
                "inventory_edit_update": "修改食材",
                "inventory_edit_delete": "删除食材",
                "inventory_edit_reset": "恢复初始库存",
            }
            rows = [
                {
                    "时间": entry["created_at"],
                    "操作": labels.get(entry["event_type"], "库存编辑"),
                    "食材": entry["payload"].get("food_name", "全部基础食材"),
                }
                for entry in inventory_edits
            ]
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    reset_controls("records")


def project_page() -> None:
    secondary_header("产品说明", "面向招聘者与产品同学，说明用户场景、Agent 工作流、职责边界、评测和迭代计划。")

    recipe_counts = recipe_catalog_counts()
    st.info(
        f"当前 Demo 覆盖 {len(FOODS)} 种内置食材、"
        f"{len(ALIASES)} 条常用别名和 {recipe_counts['recipes']} 道结构化菜谱。"
    )

    with st.expander("目标用户与核心场景", expanded=True):
        st.markdown(
            "- **目标用户：** 希望减少日常饮食决策成本、同时管理家庭食材的个人或家庭用户。\n"
            "- **即时决策：** 根据时间、口味和饮食要求，从现有食材中得到一份可执行方案。\n"
            "- **库存联动：** 在实际使用后更新食材数量，并保留前后变化与撤销入口。\n"
            "- **安全边界：** 过敏、忌口、过期、单位和库存不足由确定性规则拦截；不提供医疗建议。"
        )

    with st.expander("用户旅程与关键决策点"):
        st.markdown(
            "1. **表达需求：** 用户输入时间、口味、食材或饮食约束。\n"
            "2. **理解与检索：** 系统读取虚拟用户档案、知识条目和当前库存。\n"
            "3. **查看方案：** 用户看到结构化菜谱、推荐原因、库存来源和风险提示。\n"
            "4. **第一次确认：** 只确认方案方向，此时库存不会改变。\n"
            "5. **校正实际用量：** 用户可修改真实使用量。\n"
            "6. **第二次确认：** 用户明确授权库存事务更新。\n"
            "7. **追踪与回退：** 展示扣减前后、执行轨迹和撤销入口。"
        )

    with st.expander("功能架构与 Agent 工作流"):
        st.markdown(
            "**功能架构**\n\n"
            "- 交互层：需求输入、方案卡片、双阶段确认、库存与记录页面；\n"
            "- 编排层：LangGraph `StateGraph` 管理节点、条件路由、重试和回退；\n"
            "- 能力层：TF-IDF 检索、结构化方案生成、实体归一化和确定性校验；\n"
            "- 数据层：虚拟用户档案、知识、库存、饮食记录、事务与审计日志。\n\n"
            "**Agent 工作流**\n\n"
            "需求输入 → 意图路由 → 加载档案/知识/库存 → 实体归一化 → 方案生成 → "
            "规则校验 → 必要时修订 → 第一次确认 → 实际用量 → 第二次确认 → "
            "库存事务 → 饮食记录与审计 → 最终结果。"
        )

    with st.expander("规则与模型的职责边界"):
        st.markdown(
            "| 职责 | Mock / 可插拔 Provider | 确定性代码与数据库 |\n"
            "|---|---|---|\n"
            "| 需求理解与候选方案 | 提出结构化 `MealPlan` | 校验 Pydantic 合约 |\n"
            "| 知识参考 | 使用检索证据组织方案 | TF-IDF 只返回证据，不声明库存事实 |\n"
            "| 安全与可执行性 | 不拥有最终决定权 | 检查过敏、忌口、过期、单位、数量和范围 |\n"
            "| 库存副作用 | 不直接写库存 | 双确认后由 SQLite 原子事务执行 |\n"
            "| 公开演示 | 强制使用 Mock，不调用 GPT/Qwen | 每个会话独立临时数据库 |"
        )

    with st.expander("异常回退机制"):
        st.markdown(
            "- Provider 缺失、超时或输出不符合结构时，主项目可回退到 Mock；公开版从一开始就强制使用 Mock。\n"
            "- 方案校验失败会进入修订节点，最多按既定次数重试；仍失败时返回可理解的提示，不执行库存操作。\n"
            "- 第一次确认拒绝、第二次确认缺失或实际用量非法时，库存保持不变。\n"
            "- 事务中的任一食材检查失败会整体回滚；成功事务可通过页面撤销，并写入审计记录。"
        )

    with st.expander("我的饮食习惯（知识检索）"):
        with get_session() as session:
            rows = list_knowledge(session, DEMO_USER_ID)
        st.dataframe(
            pd.DataFrame(rows)[["title", "content", "source_type"]].rename(
                columns={"title": "内容主题", "content": "虚拟演示内容", "source_type": "信息类型"}
            ),
            use_container_width=True,
            hide_index=True,
        )
        query = st.text_input("查找相关饮食习惯", placeholder="例如：鸡胸肉和番茄", key="principle_knowledge_query")
        if query:
            results = retrieve(query, rows)
            if results:
                st.dataframe(
                    pd.DataFrame(results)[["title", "content", "score"]].rename(
                        columns={"title": "推荐参考信息", "content": "内容", "score": "相关度"}
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
            else:
                st.caption("当前虚拟饮食习惯中没有找到足够相关的内容。")

    with st.expander("系统是怎样得出结果的（Agent Trace）"):
        state = st.session_state.get("agent_state")
        if not state:
            st.info("完成一次推荐后，这里会用普通中文展示系统做过哪些步骤。")
        else:
            events = state.get("audit_events", [])
            trace = pd.DataFrame(
                [
                    {
                        "步骤": index,
                        "做了什么": NODE_LABELS.get(event.get("node_name"), event.get("node_name")),
                        "结果说明": event.get("summary"),
                        "技术名称": event.get("node_name"),
                    }
                    for index, event in enumerate(events, 1)
                ]
            )
            st.dataframe(trace, use_container_width=True, hide_index=True)
            metrics = st.columns(3)
            metrics[0].metric("执行步骤", len(events))
            metrics[1].metric("重新寻找方案", state.get("retry_count", 0))
            metrics[2].metric("未通过检查", len(state.get("validation_errors", [])))

    with st.expander("工作流回归评测"):
        st.caption("在独立的样例数据库中执行真实 Agent 流程，并读取库存和记录。评测不会改变当前会话的库存。")
        if st.button("运行四个回归场景", type="primary", key="run_experiment"):
            with st.spinner("正在执行确认、重试、拦截与回滚场景……"):
                st.session_state.workflow_results = run_workflow_evaluation()
        if results := st.session_state.get("workflow_results"):
            scenarios = {
                "confirmation_replay": "双确认、重复请求与撤销",
                "mixed_unit_overdraw": "混合单位用量超额拦截",
                "stale_confirmation": "库存变化后重新确认",
                "write_failure_retry": "数据库写入失败与重试",
            }
            steps = {
                "initial": "初始库存", "first_confirmation": "确认方案", "commit": "扣减库存",
                "replay": "重复请求", "undo": "撤销", "replay_after_undo": "撤销后重试",
                "blocked_overdraw": "阻止超额", "stock_changed": "修改库存", "revised_plan": "替换方案",
                "write_failed": "写入失败", "retry_committed": "重试提交",
            }
            by_name = {row["scenario"]: row for row in results}
            passed = sum(all(row["checks"].values()) for row in results)
            st.metric("场景通过", f"{passed} / {len(results)}")
            selected = st.selectbox("查看场景", list(by_name), format_func=scenarios.__getitem__)
            selected_result = by_name[selected]
            st.write("检查通过" if all(selected_result["checks"].values()) else "存在未通过的检查")
            table = pd.DataFrame(selected_result["steps"])
            table["step"] = table["step"].map(steps)
            st.dataframe(table.rename(columns={
                "step": "步骤", "stock_g": "鸡胸肉库存（g）", "transactions": "库存事务",
                "meal_plans": "餐单", "diet_records": "饮食记录", "commit_audits": "完成审计",
            }), use_container_width=True, hide_index=True)
        st.code("python -m services.experiments", language="bash")

    with st.expander("工程测试"):
        st.write("完整套件覆盖规则、两阶段确认、库存事务、撤销、会话隔离和 Streamlit 页面。")
        st.code("python -m pytest -q", language="bash")

    with st.expander("评测方法"):
        st.markdown(
            "- **自动化测试：** 覆盖意图路由、实体别名、规则边界、双阶段确认、事务原子性、撤销和会话隔离。\n"
            "- **工作流回归：** 使用固定样例实际执行确认、超额拦截、方案失效和写入失败，逐步核对库存与记录。\n"
            "- **bad case 分类：** 结构不合法、食材不存在、库存不足、单位不兼容、过敏/忌口、过期、"
            "需求不清与事务失败。\n"
            "- **体验验收：** 覆盖生成、两次确认、库存更新、操作记录和撤销。"
        )

    with st.expander("已知限制与后续迭代"):
        st.markdown(
            "**已知限制**\n\n"
            "- 所有用户、食材、饮食习惯和实验数据均为 synthetic/sample；没有真实用户访谈或线上效果数据。\n"
            "- 公开版只使用 Mock Provider，不代表真实 LLM 的推理质量，也不调用 GPT/Qwen。\n"
            "- 营养数据为演示估算；单位换算与替代规则覆盖有限，不构成医疗建议。\n"
            "- 临时 SQLite 适合单会话演示，不代表生产级多用户架构；服务重启后数据可能重置。\n\n"
            "**后续迭代**\n\n"
            "- 先补充任务型可用性测试脚本和统一 bad case 记录，再考虑接入真实 Provider 做受控对比；\n"
            "- 扩展单位、包装规格和替代规则，并为规则命中增加更清晰的用户解释；\n"
            "- 增加评测集版本管理与回归报告，避免只依赖单次演示结果；\n"
            "- 若进入真实试用，再设计隐私授权、数据持久化和高风险内容审核。"
        )
    reset_controls("project")


PAGES = {
    "开始体验": start_page,
    "演示库存": inventory_page,
    "使用记录": records_page,
    "产品说明": project_page,
}

with st.sidebar:
    st.title("Auto-LifeOS")
    st.caption("饮食推荐公开演示")
    selected_page = st.radio("页面导航", list(PAGES), label_visibility="collapsed", key="page_nav")
    st.divider()
    st.caption("无需登录 · 虚拟演示数据 · 不构成医疗建议")

try:
    PAGES[selected_page]()
except Exception:
    LOGGER.exception("Unhandled public demo error")
    st.error("页面暂时出现问题，请点击“恢复当前演示数据”后重试。")
    if st.button("恢复当前演示数据", key="error_reset", use_container_width=True):
        reset_current_session()
        st.rerun()

st.markdown('<div class="footer-note">Auto-LifeOS 公开演示 · 所有数据均为虚拟样例</div>', unsafe_allow_html=True)
