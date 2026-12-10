import os

import httpx
from fastapi import FastAPI, HTTPException

MAIN_URL = os.getenv("MAIN_API_URL", "http://127.0.0.1:8001")
app = FastAPI(title="API отчётов книги рецептов", redoc_url=None)


@app.get("/report", summary="Число рецептов с каждым ингредиентом")
def report():
    try:
        with httpx.Client(base_url=MAIN_URL, timeout=4) as client:
            ingredients_response = client.get("/ingredients")
            ingredients_response.raise_for_status()
            recipes_response = client.get("/recipes")
            recipes_response.raise_for_status()
            ingredients = ingredients_response.json()
            recipes = recipes_response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Основной сервис недоступен или вернул ошибку.")

    counts = {}
    # Начинаем со справочника, чтобы в отчёт попали и продукты с нулём
    for ingredient in ingredients:
        counts[ingredient["id"]] = {
            "ingredient_id": ingredient["id"],
            "name": ingredient["name"],
            "recipe_count": 0,
        }
    for recipe in recipes:
        # Каждый ингредиент засчитывается один раз за рецепт
        counted = set()
        for item in recipe["ingredients"]:
            ingredient_id = item["ingredient_id"]
            if ingredient_id not in counts:
                counts[ingredient_id] = {
                    "ingredient_id": ingredient_id,
                    "name": item["name"],
                    "recipe_count": 0,
                }
            if ingredient_id not in counted:
                counts[ingredient_id]["recipe_count"] += 1
                counted.add(ingredient_id)

    return {"recipe_count": len(recipes), "ingredients": list(counts.values())}
