import hashlib
import json
import math
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictInt

from units import UNITS

DB_PATH = Path(os.getenv("DB_PATH", "data/recipes.sqlite3"))


def connect():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


@asynccontextmanager
async def lifespan(app):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    with closing(connect()) as db:
        db.executescript(schema)
    yield


app = FastAPI(title="Основной API книги рецептов", lifespan=lifespan, redoc_url=None)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    return JSONResponse(
        {"detail": "Проверьте типы и обязательные поля по схеме запроса в Swagger."},
        status_code=422,
    )


class Ingredient(BaseModel):
    name: str


class Portion(BaseModel):
    ingredient_id: StrictInt
    quantity: float
    unit: str


class Recipe(BaseModel):
    name: str
    description: str
    cooking_time: StrictInt
    ingredients: list[Portion]


class RecipeUpdate(Recipe):
    version: str


def required(value, label, limit):
    value = value.strip()
    if not value or len(value) > limit:
        raise HTTPException(400, f"В поле «{label}» должно быть от 1 до {limit} символов.")
    return value


def require_letter(value, label):
    for character in value:
        if character.isalpha():
            return
    raise HTTPException(400, f"Поле «{label}» должно содержать хотя бы одну букву.")


def exists(db, query, item_id, message):
    if not 1 <= item_id <= 9223372036854775807:
        raise HTTPException(404, message)
    if not db.execute(query, (item_id,)).fetchone():
        raise HTTPException(404, message)


def recipe_exists(db, recipe_id):
    exists(db, "SELECT id FROM recipes WHERE id = ?", recipe_id, "Рецепт не найден.")


def ingredient_exists(db, ingredient_id):
    exists(db, "SELECT id FROM ingredients WHERE id = ?", ingredient_id, "Ингредиент не найден.")


def all_recipes(db):
    # Сначала собираем рецепты по ID, затем добавляем к каждому его состав
    recipes = {}
    for row in db.execute("SELECT * FROM recipes ORDER BY id DESC"):
        recipe = dict(row)
        recipe["ingredients"] = []
        recipes[row["id"]] = recipe

    sql = """
        SELECT ri.recipe_id, i.id AS ingredient_id, i.name, ri.quantity, ri.unit
        FROM recipe_ingredients AS ri
        JOIN ingredients AS i ON i.id = ri.ingredient_id
        ORDER BY ri.rowid
    """
    for row in db.execute(sql):
        item = dict(row)
        recipe_id = item.pop("recipe_id")
        recipes[recipe_id]["ingredients"].append(item)
    return recipes


def read_recipe(db, recipe_id):
    recipe_exists(db, recipe_id)
    row = db.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    recipe = dict(row)
    sql = """
        SELECT i.id AS ingredient_id, i.name, ri.quantity, ri.unit
        FROM recipe_ingredients AS ri
        JOIN ingredients AS i ON i.id = ri.ingredient_id
        WHERE ri.recipe_id = ?
        ORDER BY ri.rowid
    """
    recipe["ingredients"] = []
    for row in db.execute(sql, (recipe_id,)):
        recipe["ingredients"].append(dict(row))

    # Версия вычисляется из содержимого рецепта
    data = json.dumps(recipe, sort_keys=True, ensure_ascii=False)
    recipe["version"] = hashlib.sha256(data.encode("utf-8")).hexdigest()
    return recipe


@app.get("/recipes", summary="Список рецептов и фильтры")
def list_recipes(q: str = "", ingredient_id: int | None = None, max_time: int | None = None):
    if max_time is not None and max_time <= 0:
        raise HTTPException(400, "Максимальное время должно быть больше нуля.")
    if ingredient_id is not None and ingredient_id <= 0:
        raise HTTPException(400, "Выберите ингредиент из справочника.")

    with closing(connect()) as db, db:
        db.execute("BEGIN")
        recipes = all_recipes(db)
    result = []
    # casefold позволяет искать по-русски без учёта регистра
    query = q.strip().casefold()
    for recipe in recipes.values():
        if query not in recipe["name"].casefold():
            continue
        if max_time is not None and recipe["cooking_time"] > max_time:
            continue
        if ingredient_id is not None:
            found = False
            for item in recipe["ingredients"]:
                if item["ingredient_id"] == ingredient_id:
                    found = True
                    break
            if not found:
                continue
        result.append(recipe)
    return result


@app.get("/recipes/{recipe_id}", summary="Карточка рецепта")
def get_recipe(recipe_id: int):
    with closing(connect()) as db, db:
        db.execute("BEGIN")
        return read_recipe(db, recipe_id)


def save_recipe(db, recipe, recipe_id=None):
    name = required(recipe.name, "Название", 120)
    description = required(recipe.description, "Приготовление", 10000)
    require_letter(name, "Название")
    require_letter(description, "Приготовление")
    if not 1 <= recipe.cooking_time <= 2147483647:
        raise HTTPException(400, "Время должно быть целым числом от 1 до 2147483647 минут.")
    if not 1 <= len(recipe.ingredients) <= 100:
        raise HTTPException(400, "Добавьте от 1 до 100 ингредиентов.")

    seen = set()
    for item in recipe.ingredients:
        if not 1 <= item.ingredient_id <= 9223372036854775807:
            raise HTTPException(400, "Некорректный идентификатор ингредиента.")
        ingredient_exists(db, item.ingredient_id)
        if item.ingredient_id in seen:
            raise HTTPException(400, "Укажите каждый ингредиент один раз.")
        seen.add(item.ingredient_id)
        if not math.isfinite(item.quantity) or item.quantity <= 0:
            raise HTTPException(400, "Количество должно быть конечным числом больше нуля.")
        unit = item.unit.strip()
        if unit == "шт":
            item.unit = "шт."
            unit = item.unit
        if unit not in UNITS:
            raise HTTPException(400, f"Выберите единицу измерения из списка для строки {len(seen)}.")

    if recipe_id is None:
        cursor = db.execute(
            "INSERT INTO recipes (name, description, cooking_time) VALUES (?, ?, ?)",
            (name, description, recipe.cooking_time),
        )
        recipe_id = cursor.lastrowid
    else:
        db.execute(
            "UPDATE recipes SET name = ?, description = ?, cooking_time = ? WHERE id = ?",
            (name, description, recipe.cooking_time, recipe_id),
        )
        db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,))

    for item in recipe.ingredients:
        db.execute(
            "INSERT INTO recipe_ingredients VALUES (?, ?, ?, ?)",
            (recipe_id, item.ingredient_id, item.quantity, item.unit.strip()),
        )
    return read_recipe(db, recipe_id)


@app.post("/recipes", status_code=201, summary="Добавить рецепт")
def add_recipe(recipe: Recipe):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return save_recipe(db, recipe)


@app.put("/recipes/{recipe_id}", summary="Изменить рецепт и состав")
def edit_recipe(recipe_id: int, recipe: RecipeUpdate):
    with closing(connect()) as db, db:
        # Замена состава и обновление рецепта проходят в одной транзакции
        db.execute("BEGIN IMMEDIATE")
        current = read_recipe(db, recipe_id)
        if current["version"] != recipe.version:
            raise HTTPException(409, "Рецепт уже изменился. Откройте его заново и повторите изменения.")
        return save_recipe(db, recipe, recipe_id)


@app.delete("/recipes/{recipe_id}", summary="Удалить рецепт и его состав")
def delete_recipe(recipe_id: int):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recipe_exists(db, recipe_id)
        # Сначала удаляем строки, которые ссылаются на рецепт
        db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,))
        db.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
    return {"message": "Рецепт удалён."}


def read_ingredients(db):
    result = []
    for row in db.execute("SELECT id, name FROM ingredients ORDER BY id"):
        result.append(dict(row))
    return result


@app.get("/ingredients", summary="Справочник ингредиентов")
def list_ingredients():
    with closing(connect()) as db:
        return read_ingredients(db)


@app.get("/report-data", summary="Рецепты и ингредиенты для отчёта")
def report_data():
    with closing(connect()) as db, db:
        # Оба списка читаются в одной транзакции
        db.execute("BEGIN")
        ingredients = read_ingredients(db)
        recipes = list(all_recipes(db).values())
        return {"ingredients": ingredients, "recipes": recipes}


@app.get("/ingredients/{ingredient_id}", summary="Получить ингредиент")
def get_ingredient(ingredient_id: int):
    if not 1 <= ingredient_id <= 9223372036854775807:
        raise HTTPException(404, "Ингредиент не найден.")
    with closing(connect()) as db:
        row = db.execute("SELECT id, name FROM ingredients WHERE id = ?", (ingredient_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Ингредиент не найден.")
        return dict(row)


def save_ingredient(db, ingredient, ingredient_id=None):
    name = required(ingredient.name, "Название ингредиента", 120)
    for row in db.execute("SELECT id, name FROM ingredients"):
        if row["id"] != ingredient_id and row["name"].casefold() == name.casefold():
            raise HTTPException(409, "Такой ингредиент уже есть.")
    if ingredient_id is None:
        cursor = db.execute("INSERT INTO ingredients (name) VALUES (?)", (name,))
        ingredient_id = cursor.lastrowid
    else:
        ingredient_exists(db, ingredient_id)
        db.execute("UPDATE ingredients SET name = ? WHERE id = ?", (name, ingredient_id))
    return {"id": ingredient_id, "name": name}


@app.post("/ingredients", status_code=201, summary="Добавить ингредиент")
def add_ingredient(ingredient: Ingredient):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return save_ingredient(db, ingredient)


@app.put("/ingredients/{ingredient_id}", summary="Переименовать ингредиент")
def edit_ingredient(ingredient_id: int, ingredient: Ingredient):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return save_ingredient(db, ingredient, ingredient_id)


@app.delete("/ingredients/{ingredient_id}", summary="Удалить свободный ингредиент")
def delete_ingredient(ingredient_id: int):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        ingredient_exists(db, ingredient_id)
        row = db.execute(
            "SELECT 1 FROM recipe_ingredients WHERE ingredient_id = ?", (ingredient_id,)
        ).fetchone()
        if row:
            raise HTTPException(409, "Ингредиент используется. Сначала измените состав рецептов.")
        db.execute("DELETE FROM ingredients WHERE id = ?", (ingredient_id,))
    return {"message": "Ингредиент удалён."}
