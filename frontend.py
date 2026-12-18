import math
import os
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from units import UNITS

MAIN_URL = os.getenv("MAIN_API_URL", "http://127.0.0.1:8001")
REPORT_URL = os.getenv("REPORT_API_URL", "http://127.0.0.1:8002")
ROOT = Path(__file__).parent
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")
NOTICES = {
    "recipe_saved": "Рецепт сохранён.",
    "recipe_deleted": "Рецепт удалён.",
    "ingredient_saved": "Ингредиент сохранён.",
    "ingredient_deleted": "Ингредиент удалён.",
}


async def api(method, path, data=None, params=None, base_url=None, timeout=6):
    if base_url is None:
        base_url = MAIN_URL
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            response = await client.request(method, path, json=data, params=params)
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Сервис временно недоступен. Попробуйте ещё раз.")
    if response.is_error:
        detail = result.get("detail")
        if not isinstance(detail, str):
            detail = "Проверьте формат введённых данных."
        raise HTTPException(response.status_code, detail)
    return result


def page(request, template, status=200, **context):
    context["notice"] = NOTICES.get(request.query_params.get("notice"))
    return templates.TemplateResponse(
        request=request, name=template, context=context, status_code=status
    )


def redirect(path, notice):
    # После сохранения браузер открывает страницу через GET
    return RedirectResponse(f"{path}?notice={notice}", status_code=303)


@app.exception_handler(StarletteHTTPException)
async def show_error(request, error):
    message = error.detail
    if message == "Not Found":
        message = "Страница не найдена."
    if message == "Method Not Allowed":
        message = "Это действие недоступно."
    return page(request, "error.html", error.status_code, error=message)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    return page(request, "error.html", 422, error="Некорректный адрес или параметры.")


@app.get("/")
async def index(request: Request, q: str = "", ingredient_id: str = "", max_time: str = ""):
    ingredients = await api("GET", "/ingredients")
    params = {"q": q}
    if ingredient_id:
        params["ingredient_id"] = ingredient_id
    if max_time:
        params["max_time"] = max_time
    context = dict(ingredients=ingredients, q=q, ingredient_id=ingredient_id, max_time=max_time)
    try:
        recipes = await api("GET", "/recipes", params=params)
    except HTTPException as error:
        return page(request, "index.html", error.status_code, error=error.detail, **context)
    return page(request, "index.html", recipes=recipes, **context)


def empty_row():
    return {"ingredient_id": "", "quantity": "", "unit": ""}


@app.get("/recipes/new")
async def new_recipe(request: Request):
    ingredients = await api("GET", "/ingredients")
    return page(request, "recipe_form.html", title="Новый рецепт",
                action="/recipes/new", recipe={}, rows=[empty_row()], ingredients=ingredients,
                allowed_units=UNITS)


@app.get("/recipes/{recipe_id}")
async def recipe_detail(request: Request, recipe_id: int):
    recipe = await api("GET", f"/recipes/{recipe_id}")
    return page(request, "recipe.html", recipe=recipe)


@app.get("/recipes/{recipe_id}/edit")
async def edit_recipe(request: Request, recipe_id: int):
    recipe = await api("GET", f"/recipes/{recipe_id}")
    ingredients = await api("GET", "/ingredients")
    return page(request, "recipe_form.html", title="Изменить рецепт",
                action=f"/recipes/{recipe_id}/edit", recipe=recipe,
                rows=recipe["ingredients"], ingredients=ingredients, allowed_units=UNITS)


def recipe_payload(recipe, rows):
    try:
        cooking_time = int(recipe["cooking_time"])
    except ValueError:
        raise HTTPException(400, "Укажите время целым числом.")
    portions = []
    for number, row in enumerate(rows, start=1):
        # Пустую строку пропускаем, частично заполненную нужно дописать
        if not row["ingredient_id"] and not row["quantity"].strip() and not row["unit"].strip():
            continue
        if not row["ingredient_id"] or not row["quantity"].strip() or not row["unit"].strip():
            raise HTTPException(400, f"Заполните все поля в строке {number}.")
        try:
            ingredient_id = int(row["ingredient_id"])
            quantity = float(row["quantity"].replace(",", "."))
        except ValueError:
            raise HTTPException(400, f"Проверьте ингредиент и количество в строке {number}.")
        if not math.isfinite(quantity) or quantity <= 0:
            raise HTTPException(400, f"Количество в строке {number} должно быть больше нуля.")
        portions.append({"ingredient_id": ingredient_id, "quantity": quantity, "unit": row["unit"]})
    return {"name": recipe["name"], "description": recipe["description"],
            "cooking_time": cooking_time, "ingredients": portions}


@app.post("/recipes/new")
@app.post("/recipes/{recipe_id}/edit")
async def submit_recipe(request: Request, recipe_id: int | None = None):
    form = await request.form()
    recipe = {}
    for field in ("name", "description", "cooking_time", "version"):
        recipe[field] = form.get(field, "")
    ids = form.getlist("ingredient_id")
    quantities = form.getlist("quantity")
    units = form.getlist("unit")
    if len(ids) != len(quantities) or len(ids) != len(units) or len(ids) > 100:
        raise HTTPException(400, "Некорректный состав рецепта.")
    rows = []
    for index in range(len(ids)):
        rows.append({"ingredient_id": ids[index], "quantity": quantities[index], "unit": units[index]})

    title = "Новый рецепт"
    action = "/recipes/new"
    method = "POST"
    url = "/recipes"
    if recipe_id is not None:
        title = "Изменить рецепт"
        url = f"/recipes/{recipe_id}"
        action = f"{url}/edit"
        method = "PUT"
    error = None
    status = 200
    try:
        command = form.get("command", "save")
        # Добавление и удаление строк меняет форму до сохранения
        if command == "add":
            if len(rows) >= 100:
                raise HTTPException(400, "Максимум 100 строк состава.")
            rows.append(empty_row())
        elif command.startswith("remove-"):
            number = int(command.removeprefix("remove-"))
            if number < 0 or number >= len(rows):
                raise HTTPException(400, "Строка состава не найдена.")
            rows.pop(number)
        elif command == "save":
            payload = recipe_payload(recipe, rows)
            if recipe_id is not None:
                payload["version"] = recipe["version"]
            saved = await api(method, url, data=payload)
            return redirect(f"/recipes/{saved['id']}", "recipe_saved")
        else:
            raise HTTPException(400, "Неизвестное действие.")
    except ValueError:
        error = "Некорректный номер строки."
        status = 400
    except HTTPException as problem:
        error = problem.detail
        status = problem.status_code

    ingredients = []
    try:
        ingredients = await api("GET", "/ingredients")
    except HTTPException as problem:
        if error is None:
            error = problem.detail
            status = problem.status_code
    if not rows:
        rows.append(empty_row())
    return page(request, "recipe_form.html", status, title=title, action=action,
                recipe=recipe, rows=rows, ingredients=ingredients, allowed_units=UNITS, error=error)


@app.get("/ingredients")
async def ingredients_page(request: Request):
    ingredients = await api("GET", "/ingredients")
    return page(request, "ingredients.html", ingredients=ingredients)


@app.get("/ingredients/new")
@app.get("/ingredients/{ingredient_id}/edit")
async def ingredient_form(request: Request, ingredient_id: int | None = None):
    name = ""
    if ingredient_id is not None:
        ingredient = await api("GET", f"/ingredients/{ingredient_id}")
        name = ingredient["name"]
    return page(request, "ingredient_form.html", name=name, ingredient_id=ingredient_id)


@app.post("/ingredients/new")
@app.post("/ingredients/{ingredient_id}/edit")
async def submit_ingredient(request: Request, ingredient_id: int | None = None):
    form = await request.form()
    name = form.get("name", "")
    try:
        if ingredient_id is None:
            await api("POST", "/ingredients", data={"name": name})
        else:
            await api("PUT", f"/ingredients/{ingredient_id}", data={"name": name})
    except HTTPException as error:
        return page(request, "ingredient_form.html", error.status_code,
                    name=name, ingredient_id=ingredient_id, error=error.detail)
    return redirect("/ingredients", "ingredient_saved")


@app.get("/recipes/{item_id}/delete")
@app.get("/ingredients/{item_id}/delete")
async def confirm_delete(request: Request, item_id: int):
    group = request.url.path.split("/")[1]
    item = await api("GET", f"/{group}/{item_id}")
    return page(request, "delete.html", item=item, group=group)


@app.post("/recipes/{item_id}/delete")
@app.post("/ingredients/{item_id}/delete")
async def delete_item(request: Request, item_id: int):
    group = request.url.path.split("/")[1]
    try:
        await api("DELETE", f"/{group}/{item_id}")
    except HTTPException as error:
        return page(request, "error.html", error.status_code,
                    error=error.detail, back=f"/{group}" if group == "ingredients" else "/")
    if group == "recipes":
        return redirect("/", "recipe_deleted")
    return redirect("/ingredients", "ingredient_deleted")


@app.get("/report")
async def report_page(request: Request):
    report = await api("GET", "/report", base_url=REPORT_URL, timeout=12)
    return page(request, "report.html", report=report)
