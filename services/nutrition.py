from __future__ import annotations

from typing import Any

from services.units import convert_amount


REFERENCE_UNITS = {"g": "g", "kg": "g", "ml": "ml", "l": "ml", "个": "piece", "piece": "piece"}


def estimate_nutrition(ingredients: list[dict[str, Any]], inventory: list[dict[str, Any]]) -> dict[str, float]:
    totals, _ = _calculate_nutrition(ingredients, inventory)
    return totals


def estimate_actual_nutrition(ingredients: list[dict[str, Any]],
                              inventory: list[dict[str, Any]]) -> dict[str, Any]:
    totals, missing = _calculate_nutrition(ingredients, inventory)
    return {**totals, "basis": "actual_consumption", "unestimated_food_ids": sorted(missing)}


def _calculate_nutrition(ingredients: list[dict[str, Any]],
                         inventory: list[dict[str, Any]]) -> tuple[dict[str, float], set[str]]:
    by_id = {row["canonical_item_id"]: row for row in inventory}
    totals = {"calories_kcal": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0}
    missing: set[str] = set()
    for ingredient in ingredients:
        food_id = ingredient["canonical_item_id"]
        item = by_id.get(food_id)
        if not item:
            missing.add(food_id)
            continue
        nutrition_values = (
            item.get("calories_per_100g"), item.get("protein_per_100g"),
            item.get("carbs_per_100g"), item.get("fat_per_100g"),
        )
        if any(value is None for value in nutrition_values):
            missing.add(food_id)
            continue
        reference_unit = REFERENCE_UNITS[item["unit"].lower()]
        amount = convert_amount(float(ingredient["amount"]), ingredient["unit"], reference_unit)
        # Synthetic count-based foods are modeled per item and liquids per 100 mL.
        ratio = amount if reference_unit == "piece" else amount / 100
        totals["calories_kcal"] += float(item["calories_per_100g"]) * ratio
        totals["protein_g"] += float(item["protein_per_100g"]) * ratio
        totals["carbs_g"] += float(item["carbs_per_100g"]) * ratio
        totals["fat_g"] += float(item["fat_per_100g"]) * ratio
    return {key: round(value, 1) for key, value in totals.items()}, missing
