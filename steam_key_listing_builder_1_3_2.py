# -*- coding: utf-8 -*-
"""Steam Key Listing Builder — Lovsel / GGsel, version 1.3.2.
Создание карточек цифровых ключей и выдача уникального кода после оплаты.
Не предназначен для продажи аккаунтов, логинов, паролей, cookies или 2FA-кодов.
"""

import base64
import hashlib
from datetime import datetime, timezone
from lovsel_sdk import WebPlugin, ui, ValidationError, MarketplaceError

MANIFEST = {
    "id": "studio.ggsel-key-listing-builder",
    "name": "Key Listing Builder",
    "version": "1.3.2",
    "description": "Создание двуязычных карточек GGsel, публикация или черновик, обложки RU/EN и автоматическая отправка ключей.",
    "marketplace": "ggsel", "category": "automation", "icon": "🎮",
    "ui_version": 3,
    "permissions": ["products.write", "orders.read", "chats.write", "marketplace.api", "storage"],
    "capabilities": ["web_ui", "settings", "events"],
}
app = WebPlugin(MANIFEST)


def _store(ctx):
    return ctx.storage.get("key_builder_state", {}) or {}


def _save(ctx, state):
    ctx.storage.set("key_builder_state", state)


def _response_json(response):
    if isinstance(response, (dict, list)):
        return response
    method = getattr(response, "json", None)
    if callable(method):
        try:
            return method()
        except Exception as exc:
            status = getattr(response, "status_code", getattr(response, "status", "неизвестен"))
            text_method = getattr(response, "text", None)
            try:
                body = text_method() if callable(text_method) else str(text_method or "")
            except Exception:
                body = ""
            raise ValidationError("Не удалось разобрать JSON GGsel (HTTP {}): {}. Ответ: {}".format(status, str(exc)[:180], str(body)[:300]))
    raise ValidationError("GGsel вернул неожиданный тип ответа: {}.".format(type(response).__name__))


def _category_search_items(payload):
    if not isinstance(payload, dict):
        return [], {}
    data = payload.get("data")
    if isinstance(data, dict):
        data = data.get("items") or data.get("categories") or data.get("data")
    if not isinstance(data, list):
        return [], payload.get("pagination") or {}
    items = []
    for item in data:
        if not isinstance(item, dict):
            continue
        cid = item.get("id") or item.get("category_id")
        title = str(item.get("title") or item.get("name") or "").strip()
        tree = str(item.get("tree") or title).strip()
        children = item.get("has_children")
        if isinstance(children, str):
            children = children.strip().lower() in ("1", "true", "yes")
        elif children is not None:
            children = bool(children)
        if cid is None or not title or children is not False:
            continue
        items.append({"id": str(cid).strip(), "title": title, "tree": tree, "has_children": False})
    return items, payload.get("pagination") or {}


def _category_search(ctx, query, page=1):
    query = str(query or "").strip()
    if not query:
        return [], 0, False
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1
    limit = 24
    response = ctx.ggsel.request("GET", "/categories/search", params={"q": query, "page": page, "limit": limit}, version="v2")
    items, pagination = _category_search_items(_response_json(response))
    cached = ctx.storage.get("ggsel_category_choices", {}) or {}
    for item in items:
        cached[item["id"]] = {"query": query, "page": page, "title": item["title"], "tree": item["tree"]}
    if len(cached) > 1000:
        cached = dict(list(cached.items())[-1000:])
    ctx.storage.set("ggsel_category_choices", cached)
    total = pagination.get("total_count", pagination.get("total"))
    if total is None:
        total = (page - 1) * limit + len(items) + (1 if pagination.get("has_next_page") else 0)
    return items, int(total), bool(pagination.get("has_next_page"))


@app.action("search_categories")
def search_categories(ctx, data):
    query = str(data.get("query") or "").strip()
    page = max(1, int(data.get("page") or 1))
    if not query:
        return ui.choices([], total=0, note="Введите название игры, товара или категории.")
    try:
        items, total, has_next = _category_search(ctx, query, page)
    except Exception as exc:
        ctx.log("Ошибка поиска категорий GGsel: {}: {}".format(type(exc).__name__, str(exc)[:300]), "error")
        return ui.choices([], total=0, note="Не удалось найти категории GGsel. Откройте журнал плагина.")
    choices = [ui.choice(x["id"], x["tree"], subtitle="Конечная категория · ID {}".format(x["id"])) for x in items]
    if has_next and total <= (page - 1) * 24 + len(items):
        total = (page - 1) * 24 + len(items) + 1
    return ui.choices(choices, total=total, note=None if choices else "Подходящих конечных категорий не найдено.")


def _offer_id(payload):
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") or payload.get("offer") or payload.get("product") or payload
    if isinstance(data, dict):
        value = data.get("id") or data.get("offer_id")
        return str(value) if value is not None else None
    return None


def _safe_lines(uploaded):
    if not uploaded:
        return []
    try:
        lines = uploaded.lines()
    except Exception:
        try:
            lines = uploaded.text().splitlines()
        except Exception:
            lines = []
    return [str(line).strip() for line in lines if str(line).strip()]


def _codes_from_inputs(uploaded, manual_text):
    file_codes = _safe_lines(uploaded)
    text_codes = [line.strip() for line in str(manual_text or "").splitlines() if line.strip()]
    if file_codes and text_codes:
        raise ValidationError({"codes_text": "Выберите один способ: TXT-файл или ручной ввод, не оба сразу."})
    codes = file_codes or text_codes
    if not codes:
        raise ValidationError({"codes_text": "Добавьте коды вручную или загрузите TXT-файл."})
    if len(codes) != len(set(codes)):
        raise ValidationError({"codes_text": "В выбранном источнике есть повторяющиеся коды."})
    return codes


def _make_description(game, platform, region, edition, notes):
    parts = ["{} — цифровой ключ активации".format(game), "Платформа: {}.".format(platform or "указана в названии товара"),
             "Регион активации: {}.".format(region or "уточните перед покупкой"),
             "Издание/версия: {}.".format(edition or "см. название товара"), "",
             "После оплаты покупатель получит один уникальный код активации в чате заказа.",
             "Перед покупкой проверьте соответствие региона и платформы вашему аккаунту. Ключ предназначен для однократной активации."]
    if notes:
        parts.extend(["", "Дополнительная информация:", notes.strip()])
    return "\n".join(parts)


def _make_description_en(game, platform, region, edition, notes):
    """Английский шаблон. Позже эту функцию можно заменить ИИ-генерацией без изменения API-логики."""
    parts = [
        "{} — digital activation key".format(game),
        "Platform: {}.".format(platform or "please refer to the product title"),
        "Activation region: {}.".format(region or "please confirm before purchasing"),
        "Edition/version: {}.".format(edition or "please refer to the product title"),
        "",
        "After payment, you will receive one unique activation code in the order chat.",
        "Before purchasing, make sure the region and platform are compatible with your account. The key can be activated once.",
    ]
    # Свободные заметки не копируем в EN как русский текст. Добавим их в EN только если они уже написаны латиницей.
    if notes and any("a" <= ch.lower() <= "z" for ch in notes):
        parts.extend(["", "Additional information:", notes.strip()])
    return "\n".join(parts)


def _cover_info(uploaded):
    """Проверяет сигнатуру и возвращает Data URI, который использует веб-кабинет GGsel."""
    content = getattr(uploaded, "content", None)
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise ValidationError({"cover": "Не удалось прочитать содержимое обложки как байты."})
    content = bytes(content)
    mime = (getattr(uploaded, "mime", "") or "").lower()
    name = getattr(uploaded, "name", "") or "без имени"
    if content.startswith(b"\xff\xd8\xff"):
        detected, signature = "image/jpeg", "JPEG"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        detected, signature = "image/png", "PNG"
    elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        detected, signature = "image/webp", "WEBP"
    else:
        detected, signature = "unknown", content[:12].hex()
    if detected == "unknown":
        raise ValidationError({"cover": "Формат файла не распознан (сигнатура {}). Пересохраните как JPEG или PNG.".format(signature)})
    encoded = base64.b64encode(content).decode("ascii")
    data_uri = "data:{};base64,{}".format(detected, encoded)
    return data_uri, {"name": str(name)[:100], "declared_mime": mime or "не указан", "detected_mime": detected,
                      "signature": signature, "bytes": len(content), "base64_chars": len(encoded),
                      "sha256_12": hashlib.sha256(content).hexdigest()[:12]}


def _check_api_error(payload):
    if not isinstance(payload, dict):
        return None
    entity = payload.get("entity") or {}
    api_error = (payload.get("error") or payload.get("errors") or
                 (entity.get("description") if isinstance(entity, dict) else None))
    if payload.get("code") == "FAILED_TO_SAVE" or api_error:
        return str(api_error or payload.get("code"))[:300]
    return None


def _upload_offer_covers(ctx, offer_id, cover_ru, cover_en):
    errors, uploaded = [], []
    for language, field_name, cover_data in (("RU", "cover_image_ru", cover_ru), ("EN", "cover_image_en", cover_en)):
        if not cover_data:
            continue
        try:
            response = ctx.ggsel.request("PATCH", "/offers/{}".format(offer_id), json={field_name: cover_data}, version="v2")
            payload = _response_json(response)
            status = getattr(response, "status_code", getattr(response, "status", None))
            if status is not None and int(status) >= 400:
                raise RuntimeError("HTTP {}: {}".format(status, str(payload)[:300]))
            api_error = _check_api_error(payload)
            if api_error:
                raise RuntimeError(api_error)
            uploaded.append(language)
        except Exception as exc:
            errors.append("{}: {}".format(language, str(getattr(exc, "message", exc))[:300]))
            ctx.log("Карточка {} создана, но обложка {} не загрузилась: {}".format(offer_id, language, errors[-1]), "warning")
    return uploaded, errors


def _find_job_id(payload):
    """Извлекает идентификатор фоновой задачи из ответа GGsel, не предполагая единую оболочку JSON."""
    if isinstance(payload, dict):
        for key in ("job_id", "id"):
            value = payload.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        for key in ("data", "result", "job", "entity"):
            value = payload.get(key)
            found = _find_job_id(value) if isinstance(value, dict) else None
            if found:
                return found
    return None


def _offer_status(payload):
    """Возвращает status карточки из типичных оболочек ответа Get offer."""
    if isinstance(payload, dict):
        for key in ("status", "offer_status"):
            value = payload.get(key)
            if isinstance(value, str):
                return value.lower()
        for key in ("data", "offer", "entity", "result"):
            value = payload.get(key)
            if isinstance(value, dict):
                found = _offer_status(value)
                if found:
                    return found
    return None


def _activate_offer(ctx, offer_id):
    """Ставит активацию в очередь и проверяет её результат, если GGsel вернул job_id."""
    response = ctx.ggsel.request("POST", "/offers/batch_activate", json={"offer_ids": [int(offer_id)]}, version="v2")
    payload = _response_json(response)
    http_status = getattr(response, "status_code", getattr(response, "status", None))
    if http_status is not None and int(http_status) >= 400:
        raise RuntimeError("HTTP {}: {}".format(http_status, str(payload)[:300]))
    api_error = _check_api_error(payload)
    if api_error:
        raise RuntimeError(api_error)
    job_id = _find_job_id(payload)
    result = {"activation_status": "queued", "activation_response": str(payload)[:1000]}
    if job_id:
        result["activation_job_id"] = job_id
        try:
            job_response = ctx.ggsel.request("GET", "/async_job_results/{}".format(job_id), version="v2")
            job_payload = _response_json(job_response)
            job_http = getattr(job_response, "status_code", getattr(job_response, "status", None))
            if job_http is not None and int(job_http) >= 400:
                raise RuntimeError("HTTP {}: {}".format(job_http, str(job_payload)[:250]))
            job_status = str(job_payload.get("status") or "").lower() if isinstance(job_payload, dict) else ""
            result["activation_job_status"] = job_status or "unknown"
            result["activation_job_response"] = str(job_payload)[:1000]
            if job_status == "failed":
                result["activation_status"] = "failed"
            elif job_status == "completed":
                # Completed означает завершение фоновой задачи, но не гарантирует active для конкретной карточки.
                offer_response = ctx.ggsel.request("GET", "/offers/{}".format(offer_id), version="v2")
                offer_payload = _response_json(offer_response)
                offer_http = getattr(offer_response, "status_code", getattr(offer_response, "status", None))
                if offer_http is not None and int(offer_http) >= 400:
                    raise RuntimeError("Не удалось проверить карточку: HTTP {}".format(offer_http))
                actual_status = _offer_status(offer_payload)
                result["ggsel_status"] = actual_status or "unknown"
                result["activation_status"] = "active" if actual_status == "active" else "completed_unverified"
        except Exception as exc:
            result["activation_check_error"] = str(exc)[:500]
    return result


@app.page("builder", "Создать карточку", icon="plus-circle")
def builder_page(ctx, params):
    offers = _store(ctx).get("offers", {})
    total_codes = sum(len(x.get("codes", [])) for x in offers.values())
    return [
        ui.header("Создание карточки GGsel", "Создавайте предложения для передаваемых цифровых ключей и лицензий."),
        ui.stats([ui.stat("Карточек создано", len(offers)), ui.stat("Кодов на складе", total_codes)]),
        ui.alert("Только цифровые ключи и лицензии. Не загружайте логины, пароли, cookies, аккаунты или 2FA-коды.", tone="warning"),
        ui.form("create_offer", [
            ui.field.text("game", "Название игры / товара", required=True),
            ui.field.number("price", "Цена, RUB", min=1, required=True),
            ui.field.picker("category_id", "Категория GGsel", source="search_categories", mode="list", required=True,
                            hint="Поиск по названию; выбирайте конечную категорию."),
            ui.field.text("platform", "Платформа", default="Steam"),
            ui.field.text("region", "Регион активации", required=True, placeholder="Global / Европа / Россия"),
            ui.field.text("edition", "Издание / версия", default="Standard"),
            ui.field.textarea("notes", "Дополнительные условия (RU)", rows=4),
            ui.field.file("cover", "Обложка товара (RU, также используется для EN)", accept=".png,.jpg,.jpeg,.webp", max_mb=2, required=True),
            ui.field.file("cover_en", "Отдельная обложка для английской версии (необязательно)", accept=".png,.jpg,.jpeg,.webp", max_mb=2, required=False),
            ui.field.textarea("codes_text", "Коды вручную — один ключ на строку", rows=6),
            ui.field.file("codes", "ИЛИ TXT-файл со складом", accept=".txt", max_mb=5),
        ], submit="Создать и опубликовать", action="create_offer",
           secondary=[ui.button("Создать и сохранить в черновики", action="create_draft",
                                variant="soft", icon="file-text")]),
        ui.text("Для склада выберите один способ: ручной ввод или TXT-файл. Если отдельная EN-обложка не загружена, изображение RU будет использовано для обеих языковых версий. Каждый оплаченный заказ получает следующий свободный ключ.")]


@app.action("create_offer", confirm="Создать карточку GGsel и отправить её на публикацию?")
def create_offer(ctx, data):
    return _create_offer(ctx, data, publish_now=True)


@app.action("create_draft", confirm="Создать новое предложение GGsel как черновик?")
def create_draft(ctx, data):
    return _create_offer(ctx, data, publish_now=False)


def _create_offer(ctx, data, publish_now):
    game = str(data.get("game", "")).strip()
    region = str(data.get("region", "")).strip()
    price = float(data.get("price") or 0)
    category_text = str(data.get("category_id") or "").strip()
    if not category_text.isdigit():
        raise ValidationError({"category_id": "Выберите категорию из списка GGsel."})
    cached = (ctx.storage.get("ggsel_category_choices", {}) or {}).get(category_text)
    if not cached or not cached.get("query"):
        raise ValidationError({"category_id": "Выберите конечную категорию через поиск GGsel."})
    try:
        verified, _, _ = _category_search(ctx, cached["query"], cached.get("page", 1))
    except Exception as exc:
        raise ValidationError({"category_id": "Не удалось повторно проверить категорию: {}".format(exc)})
    if not any(x["id"] == category_text for x in verified):
        raise ValidationError({"category_id": "Категория больше не найдена или не является конечной. Найдите её заново."})
    codes = _codes_from_inputs(data.get("codes"), data.get("codes_text"))
    if not game:
        raise ValidationError({"game": "Укажите название игры или товара."})
    if price <= 0:
        raise ValidationError({"price": "Цена должна быть больше нуля."})
    if not region:
        raise ValidationError({"region": "Укажите регион активации."})
    platform = str(data.get("platform") or "Steam")
    edition = str(data.get("edition") or "Standard")
    notes = str(data.get("notes") or "")
    description = _make_description(game, platform, region, edition, notes)
    description_en = _make_description_en(game, platform, region, edition, notes)

    uploaded_cover = data.get("cover")
    uploaded_cover_en = data.get("cover_en")
    if not uploaded_cover:
        raise ValidationError({"cover": "Загрузите основную обложку. Она будет использована для RU и EN, если отдельная EN-обложка не выбрана."})
    cover, info = _cover_info(uploaded_cover)
    ctx.log("Диагностика основной обложки перед загрузкой RU/EN: {}".format(info), "info")
    if uploaded_cover_en:
        cover_en, info_en = _cover_info(uploaded_cover_en)
        ctx.log("Диагностика отдельной английской обложки: {}".format(info_en), "info")
    else:
        cover_en = cover
        ctx.log("Отдельная EN-обложка не выбрана: для RU и EN будет использовано одно изображение.", "info")

    request_body = {
        "title_ru": "{} — ключ активации".format(game), "title_en": "{} — activation key".format(game),
        "description_ru": description, "description_en": description_en,
        "instructions_ru": "После оплаты получите уникальный код в чате заказа. Активируйте его только в указанном регионе и на указанной платформе.",
        "instructions_en": "After payment, a unique activation code will be sent in the order chat. Redeem it only in the specified region and platform.",
        "price": price, "currency": "RUB", "is_autoselling": False, "category_id": int(category_text),
        "min_quantity": 1, "max_quantity": 1, "quantity": len(codes), "is_unlimited_quantity": False, "delivery": "manual",
    }
    try:
        response = ctx.ggsel.request("POST", "/offers", json=request_body, version="v2")
        payload = _response_json(response)
    except MarketplaceError as exc:
        if getattr(exc, "unknown_result", False):
            raise ValidationError("GGsel не подтвердил результат создания. Проверьте список товаров перед повторной отправкой, чтобы не создать дубль.")
        raise ValidationError("GGsel отклонил создание карточки: " + exc.message)
    offer_id = _offer_id(payload)
    if not offer_id:
        raise ValidationError("GGsel ответил, но ID предложения не найден. Проверьте кабинет; не отправляйте форму повторно до проверки.")

    state = _store(ctx)
    offers = state.setdefault("offers", {})
    if offer_id in offers:
        raise ValidationError("Предложение {} уже зарегистрировано в локальном складе.".format(offer_id))
    offers[offer_id] = {"game": game, "price": price, "codes": codes,
                        "created_at": datetime.now(timezone.utc).isoformat(), "delivered_orders": {},
                        "cover_status": "pending", "cover_en_status": "pending", "description_en": description_en,
                        "activation_status": "draft", "publish_requested": bool(publish_now)}
    state["offers"] = offers
    _save(ctx, state)

    uploaded_languages, upload_errors = _upload_offer_covers(ctx, offer_id, cover, cover_en)
    for language in ("RU", "EN"):
        status_key = "cover_status" if language == "RU" else "cover_en_status"
        if language in uploaded_languages:
            offers[offer_id][status_key] = "uploaded"
        else:
            offers[offer_id][status_key] = "upload_failed"
            matching = next((e for e in upload_errors if e.startswith(language + ":")), None)
            if matching:
                offers[offer_id]["cover_{}_error".format(language.lower())] = matching.split(":", 1)[-1].strip()
        _save(ctx, state)

    if upload_errors:
        offers[offer_id]["activation_status"] = "blocked_cover_error"
        _save(ctx, state)
        return ui.result("Черновик GGsel создан, ID: {}. В локальный склад сохранено {} кодов. Загружены обложки: {}. Ошибки: {}. Публикация не запускалась. Исправьте обложки на вкладке «Загрузить обложку» и не отправляйте форму повторно — карточка уже создана.".format(
            offer_id, len(codes), ", ".join(uploaded_languages) or "нет", " | ".join(upload_errors)), tone="warning")

    if publish_now:
        offers[offer_id]["activation_status"] = "activation_queued"
        _save(ctx, state)
        try:
            activation = _activate_offer(ctx, offer_id)
            offers[offer_id].update(activation)
            _save(ctx, state)
            activation_status = activation.get("activation_status")
            if activation_status == "active":
                message = "Карточка опубликована и GGsel подтвердил статус active."
                tone = "success"
            elif activation_status == "failed":
                message = "GGsel завершил задачу активации с ошибкой. Карточка не подтверждена как опубликованная; проверьте кабинет и журнал."
                tone = "warning"
            else:
                message = "GGsel принял запрос на публикацию. Задача выполняется или результат пока не подтверждён. Это ещё не означает, что карточка уже доступна покупателям."
                tone = "warning"
            job = " ID задачи: {}.".format(activation.get("activation_job_id")) if activation.get("activation_job_id") else ""
            return ui.result("{} ID GGsel: {}.{} Склад сохранён: {} кодов. Статус: {}.".format(message, offer_id, job, len(codes), activation_status or "queued"), tone=tone)
        except Exception as exc:
            offers[offer_id]["activation_status"] = "activation_error"
            offers[offer_id]["activation_error"] = str(exc)[:500]
            _save(ctx, state)
            ctx.log("Не удалось запустить активацию предложения {}: {}".format(offer_id, str(exc)[:500]), "warning")
            return ui.result("Карточка создана как черновик, обложки загружены, склад сохранён ({} кодов), но запрос публикации не прошёл: {}. Проверьте карточку в GGsel; повторно форму не отправляйте.".format(len(codes), str(exc)[:300]), tone="warning")

    offers[offer_id]["activation_status"] = "draft"
    _save(ctx, state)
    return ui.result("Черновик создан, английское описание сформировано автоматически, обе обложки загружены ({}). ID GGsel: {}. В локальный склад добавлено {} кодов.".format(
        ", ".join(uploaded_languages), offer_id, len(codes)), tone="success")


@app.page("cover", "Загрузить обложку", icon="image")
def cover_page(ctx, params):
    return [
        ui.header("Загрузить обложки существующего предложения", "Обновляет выбранные языковые обложки через официальный Seller API. Новая карточка и склад кодов не создаются и не изменяются."),
        ui.alert("Можно загрузить русскую, английскую или обе обложки. Не выбранные языки останутся без изменений.", tone="info"),
        ui.form("upload_existing_cover", [
            ui.field.text("offer_id", "ID предложения GGsel", required=True),
            ui.field.file("cover", "Обложка на русском (RU)", accept=".png,.jpg,.jpeg,.webp", max_mb=2, required=False),
            ui.field.file("cover_en", "Обложка на английском (EN)", accept=".png,.jpg,.jpeg,.webp", max_mb=2, required=False),
        ], submit="Загрузить выбранные обложки", action="upload_existing_cover"),
    ]


@app.action("upload_existing_cover", confirm="Отправить выбранные обложки для указанного предложения GGsel?")
def upload_existing_cover(ctx, data):
    offer_id = str(data.get("offer_id") or "").strip()
    if not offer_id.isdigit():
        raise ValidationError({"offer_id": "Укажите числовой ID предложения GGsel."})
    uploads = [("RU", "cover", "cover_image_ru"), ("EN", "cover_en", "cover_image_en")]
    selected = [(language, data.get(input_name), api_field) for language, input_name, api_field in uploads if data.get(input_name)]
    if not selected:
        raise ValidationError("Выберите хотя бы одну обложку: RU или EN.")
    results, errors = [], []
    for language, uploaded, api_field in selected:
        cover_data_uri, info = _cover_info(uploaded)
        ctx.log("Диагностика обложки {} для существующего предложения {}: {}".format(language, offer_id, info), "info")
        try:
            response = ctx.ggsel.request("PATCH", "/offers/{}".format(offer_id), json={api_field: cover_data_uri}, version="v2")
            payload = _response_json(response)
            status = getattr(response, "status_code", getattr(response, "status", None))
            if status is not None and int(status) >= 400:
                raise RuntimeError("HTTP {}: {}".format(status, str(payload)[:300]))
            api_error = _check_api_error(payload)
            if api_error:
                raise RuntimeError(api_error)
            results.append(language)
        except Exception as exc:
            error = str(getattr(exc, "message", exc))[:300]
            errors.append("{}: {}".format(language, error))
            ctx.log("Не удалось загрузить обложку {} предложения {} через Seller API v2: {}".format(language, offer_id, error), "warning")
    state = _store(ctx)
    offers = state.get("offers", {})
    if offer_id in offers:
        for language in results:
            status_key = "cover_status" if language == "RU" else "cover_en_status"
            offers[offer_id][status_key] = "uploaded"
            offers[offer_id].pop("cover_{}_error".format(language.lower()), None)
        for language_error in errors:
            language = language_error.split(":", 1)[0]
            status_key = "cover_status" if language == "RU" else "cover_en_status"
            offers[offer_id][status_key] = "upload_failed"
            offers[offer_id]["cover_{}_error".format(language.lower())] = language_error.split(":", 1)[-1].strip()
        state["offers"] = offers
        _save(ctx, state)
    if errors:
        raise ValidationError("Загружены: {}. Ошибки: {}. Карточка и склад кодов не изменялись.".format(", ".join(results) or "нет", " | ".join(errors)))
    ctx.log("Обложки {} предложения {} успешно отправлены через Seller API v2.".format(", ".join(results), offer_id), "success")
    return ui.result("Запрос на загрузку обложек ({}) принят. ID GGsel: {}. Проверьте изображения в кабинете продавца.".format(", ".join(results), offer_id), tone="success")


@app.on("new_order")
def deliver_code(ctx, event):
    order = event.get("order") or {}
    order_id = str(order.get("id") or "")
    product_id = str(order.get("product_id") or "")
    chat_id = order.get("chat_id")
    if not order_id or not product_id or not chat_id:
        ctx.log("Заказ без id/product_id/chat_id: выдача пропущена.", "warning")
        return
    state = _store(ctx)
    offers = state.get("offers", {})
    item = offers.get(product_id)
    if not item:
        return
    delivered = item.setdefault("delivered_orders", {})
    if order_id in delivered:
        return
    codes = item.get("codes", [])
    if not codes:
        ctx.ggsel.send_message(chat_id, "По заказу {} временно нет свободного кода. Продавец проверит склад и ответит в этом чате.".format(order_id))
        delivered[order_id] = {"status": "out_of_stock", "at": datetime.now(timezone.utc).isoformat()}
        _save(ctx, state)
        return
    code = codes.pop(0)
    delivered[order_id] = {"status": "sending", "at": datetime.now(timezone.utc).isoformat()}
    item["codes"] = codes
    offers[product_id] = item
    state["offers"] = offers
    _save(ctx, state)
    message = "Спасибо за покупку!\nВаш цифровой ключ для «{}»:\n\n{}\n\nИспользуйте код согласно региону и платформе, указанным в карточке.".format(item.get("game", "товара"), code)
    try:
        ctx.ggsel.send_message(chat_id, message)
        delivered[order_id]["status"] = "sent"
        delivered[order_id]["sent_at"] = datetime.now(timezone.utc).isoformat()
        ctx.log("Код отправлен по заказу {}.".format(order_id), "success")
    except Exception as exc:
        delivered[order_id]["status"] = "check_manually"
        delivered[order_id]["error"] = str(exc)[:300]
        ctx.log("Не удалось подтвердить отправку заказа {}. Проверьте чат вручную; код не будет выдан повторно автоматически.".format(order_id), "warning")
    offers[product_id] = item
    state["offers"] = offers
    _save(ctx, state)


@app.action("check_activation")
def check_activation(ctx, data):
    offer_id = str(data.get("offer_id") or "").strip()
    if not offer_id.isdigit():
        raise ValidationError({"offer_id": "Укажите числовой ID предложения GGsel."})
    state = _store(ctx)
    offers = state.get("offers", {})
    item = offers.get(offer_id)
    if not item:
        raise ValidationError({"offer_id": "Этот ID не найден в локальном складе плагина."})
    job_id = item.get("activation_job_id")
    job_status = None
    if job_id:
        job_response = ctx.ggsel.request("GET", "/async_job_results/{}".format(job_id), version="v2")
        job_payload = _response_json(job_response)
        job_http = getattr(job_response, "status_code", getattr(job_response, "status", None))
        if job_http is not None and int(job_http) >= 400:
            raise ValidationError("GGsel не вернул результат задачи (HTTP {}). Попробуйте позже.".format(job_http))
        job_status = str(job_payload.get("status") or "").lower() if isinstance(job_payload, dict) else ""
        item["activation_job_status"] = job_status or "unknown"
        if job_status == "failed":
            item["activation_status"] = "failed"
            item["activation_job_response"] = str(job_payload)[:1000]
    offer_response = ctx.ggsel.request("GET", "/offers/{}".format(offer_id), version="v2")
    offer_payload = _response_json(offer_response)
    offer_http = getattr(offer_response, "status_code", getattr(offer_response, "status", None))
    if offer_http is not None and int(offer_http) >= 400:
        raise ValidationError("Не удалось проверить карточку GGsel (HTTP {}).".format(offer_http))
    actual_status = _offer_status(offer_payload)
    item["ggsel_status"] = actual_status or "unknown"
    if actual_status == "active":
        item["activation_status"] = "active"
    elif job_status == "failed":
        item["activation_status"] = "failed"
    elif job_status == "pending":
        item["activation_status"] = "activation_queued"
    elif actual_status == "draft":
        item["activation_status"] = "draft"
    else:
        item["activation_status"] = "completed_unverified" if job_status == "completed" else "status_unconfirmed"
    item["activation_checked_at"] = datetime.now(timezone.utc).isoformat()
    offers[offer_id] = item
    state["offers"] = offers
    _save(ctx, state)
    return ui.result("Статус GGsel: {}. Статус задачи: {}. Статус плагина: {}.".format(
        actual_status or "не получен", job_status or "нет данных", item["activation_status"]),
        tone="success" if actual_status == "active" else "warning")


@app.page("stock", "Склад и журнал", icon="package")
def stock_page(ctx, params):
    offers = _store(ctx).get("offers", {})
    rows = []
    for offer_id, item in offers.items():
        statuses = item.get("delivered_orders", {})
        rows.append({"offer_id": offer_id, "game": item.get("game", "—"), "codes_left": len(item.get("codes", [])),
                     "sent": sum(1 for x in statuses.values() if x.get("status") == "sent"),
                     "needs_check": sum(1 for x in statuses.values() if x.get("status") in ("check_manually", "out_of_stock")),
                     "cover": "RU: {} / EN: {}".format(item.get("cover_status", "—"), item.get("cover_en_status", "—")),
                     "activation": item.get("activation_status", "—")})
    return [ui.header("Склад цифровых ключей", "Остатки, результаты автоматической отправки и статусы публикации."),
            ui.form("check_activation", [ui.field.text("offer_id", "Проверить статус публикации по ID GGsel", required=True)],
                    submit="Проверить статус", action="check_activation"),
            ui.table([ui.column("offer_id", "ID GGsel"), ui.column("game", "Товар"),
                      ui.column("codes_left", "Кодов осталось", align="right"), ui.column("sent", "Отправлено", align="right"),
                      ui.column("needs_check", "Требуют проверки", align="right"), ui.column("cover", "Обложки RU / EN"),
                      ui.column("activation", "Публикация")],
                     rows, searchable=True, empty_text="Пока нет карточек, созданных этим плагином."),
            ui.alert("Если отправка кода оборвалась, проверьте чат заказа. Плагин не повторяет её автоматически, чтобы не выдать код дважды.", tone="info")]


@app.page("help", "Инструкция", icon="book-open")
def help_page(ctx, params):
    return [ui.header("Как пользоваться"),
            ui.text("1. Укажите название, цену, категорию, регион и условия активации.\n\n2. Загрузите основную обложку RU. Если отдельную EN-обложку не выбрать, одно изображение будет использовано для обеих языковых версий.\n\n3. Английское описание формируется автоматически по названию, платформе, региону и изданию.\n\n4. Добавьте склад: TXT-файл или один ключ на строку вручную.\n\n5. Внизу формы выберите одно из двух действий: «Создать и сохранить в черновики» или «Создать и опубликовать».\n\n6. Публикация запускается только после успешной загрузки обеих обложек RU и EN. Если загрузка обложки завершилась ошибкой, активация не запускается, а карточка и склад остаются сохранёнными.\n\n7. GGsel выполняет активацию асинхронно. Ответ о постановке задачи в очередь ещё не означает, что карточка опубликована. Если API вернул ID задачи, плагин проверит её результат; подтвердить публикацию он сможет только после получения статуса карточки active.\n\n8. Если статус ещё не подтверждён, откройте «Склад и журнал», введите ID предложения и нажмите «Проверить статус».\n\n9. Для изменения обложек существующего предложения используйте вкладку «Загрузить обложку».\n\n10. После оплаты событие new_order отправит один ключ в чат заказа. Остатки и статусы публикации доступны на странице «Склад и журнал»."),
            ui.text("Плагин предназначен только для передаваемых цифровых ключей и лицензий, а не для продажи аккаунтов или передачи логинов и паролей.")]
