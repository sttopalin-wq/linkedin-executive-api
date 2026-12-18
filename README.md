# LinkedIn Executive Directory API

FastAPI-сервис ищет действующих руководителей компании через HarvestAPI, извлекает email и Telegram из описаний текущих должностей, по запросу обогащает профили и кэширует результат в Redis.

## Быстрый запуск

Требуются Docker и Docker Compose. Создайте локальный `.env`, задайте два уникальных ключа и запустите сервис:

```bash
cp .env.example .env
# Отредактируйте .env: SERVICE_API_KEY и HARVEST_API_KEY

docker compose up --build -d
docker compose ps
```

Проверка состояния, без ключа:

```bash
curl http://localhost:8000/health
```

Пример ответа: `{"status":"ok","redis":"ok"}`. При недоступности Redis healthcheck возвращает HTTP 503.

## Запрос руководителей

```bash
curl -G 'http://localhost:8000/api/v1/employees' \
  -H "X-API-Key: ${SERVICE_API_KEY}" \
  --data-urlencode 'company=Яндекс' \
  --data-urlencode 'limit=5' \
  --data-urlencode 'find_email=false'
```

Обогащение профилей email и веб-сайтами, с игнорированием кэша:

```bash
curl -G 'http://localhost:8000/api/v1/employees' \
  -H "X-API-Key: ${SERVICE_API_KEY}" \
  --data-urlencode 'company=Sber' \
  --data-urlencode 'limit=5' \
  --data-urlencode 'find_email=true' \
  --data-urlencode 'force_refresh=true'
```

Выгрузка в CSV (для Excel): добавьте `--data-urlencode 'format=csv'` и `-o employees.csv`.

При `find_email=true` сбой обогащения отдельного профиля не роняет запрос: такой сотрудник возвращается без доп. контактов, а неполный ответ не кэшируется. Если не удалось обогатить ни один профиль, возвращается ошибка.

`company` обязателен, от 2 до 150 символов. `limit` по умолчанию равен `DEFAULT_LIMIT` (5) и ограничен диапазоном 1–50. `find_email` и `force_refresh` по умолчанию равны `false`, `format` — `json` или `csv`.

Пример структуры ответа:

```json
{
  "company_query": "Яндекс",
  "company_found": "Yandex",
  "cached": false,
  "total_found": 1,
  "employees": [
    {
      "full_name": "Иван Иванов",
      "position": "Head of Product",
      "is_current": true,
      "linkedin_url": "https://www.linkedin.com/in/example/",
      "location": "Москва, Россия",
      "contacts": {
        "email": null,
        "phone": null,
        "telegram": null,
        "website": null
      }
    }
  ]
}
```

Все ключи `contacts` всегда присутствуют; неизвестные значения равны `null`. `total_found` считает записи в ответе после фильтрации и ограничения `limit`, а не общее число сотрудников компании.

## Точечное обогащение и экономия бюджета

Платные вызовы HarvestAPI: поиск компании (~$0.004), поиск руководителей (~$0.10) и обогащение профиля с `findEmail` (дороже всего, за каждый профиль). Кэш разделён на три независимых слоя (TTL `CACHE_TTL_SECONDS`, по умолчанию 14 дней), поэтому ничего не оплачивается дважды:

| Слой | Ключ Redis | Что хранит |
|---|---|---|
| 1 | `comp:{company}` | результат `company-search`: найденное название и URL компании |
| 2 | `leads:{company-slug}` | отфильтрованные актуальные руководители из `lead-search` до обрезки по `limit` |
| 3 | `prof_enrich:{linkedin-url}` | результат платного обогащения конкретного профиля |

Сценарий:

```bash
# 1. Дёшево: компания + руководители, без email (платно: company-search + lead-search)
curl -G 'http://localhost:8000/api/v1/employees' -H "X-API-Key: ${SERVICE_API_KEY}" \
  --data-urlencode 'company=Yandex' --data-urlencode 'limit=5' --data-urlencode 'find_email=false'

# 2. Позже тот же запрос с email: company-search и lead-search НЕ повторяются,
#    платный /linkedin/profile вызывается только для тех из топ-5, кого ещё нет в prof_enrich
curl -G 'http://localhost:8000/api/v1/employees' -H "X-API-Key: ${SERVICE_API_KEY}" \
  --data-urlencode 'company=Yandex' --data-urlencode 'limit=5' --data-urlencode 'find_email=true'
```

- `find_email=false` бесплатно подмешивает email/Telegram/сайт, если профиль уже есть в `prof_enrich:`.
- Если `limit` больше, чем набрано в `leads:` (и список не исчерпан), lead-search выполняется заново с новым `limit`; company-search при этом не повторяется.
- `force_refresh=true` обходит все слои и оплачивает вызовы заново (профили — только при `find_email=true`).
- Поле `cached` равно `true`, если для ответа не было ни одного платного вызова.

### `POST /api/v1/employees/enrich`

Обогащает только указанные профили (например, 1–2 человека, по которым внешний сервис не нашёл контакты). Нужен `X-API-Key`, действует общий rate limit.

```bash
curl -X POST 'http://localhost:8000/api/v1/employees/enrich' \
  -H "X-API-Key: ${SERVICE_API_KEY}" -H 'Content-Type: application/json' \
  -d '{"linkedin_urls": ["https://www.linkedin.com/in/example/"], "force_refresh": false}'
```

- `linkedin_urls`: 1–20 ссылок вида `https://*.linkedin.com/in/<id>`; другие домены и пути дают `422`. Дубликаты (после нормализации регистра, `www`, слэша и query) обрабатываются один раз.
- Для каждого URL сначала проверяется `prof_enrich:`; при промахе или `force_refresh=true` вызывается `/linkedin/profile` (только `query=<url>` и `findEmail=true`: `url` и `main=true` отключают поиск email, проверено вживую) с общим семафором и ретраями.
- Сбой одного профиля не роняет батч: у него `error` с причиной и пустые контакты, неудачный результат не кэшируется.

```json
{
  "enriched_count": 1,
  "from_cache_count": 0,
  "failed_count": 1,
  "employees": [
    {
      "full_name": "Anna Lee", "position": "CEO", "company": "Acme", "is_current": true,
      "linkedin_url": "https://www.linkedin.com/in/example/", "location": "Berlin",
      "contacts": {"email": "a@acme.com", "phone": null, "telegram": "@acme_ceo", "website": "https://acme.com"},
      "from_cache": false, "error": null
    }
  ]
}
```

`email` выбирается из ответа HarvestAPI: сначала доставляемые адреса с максимальным `qualityScore`, иначе первый доступный.

## География (РФ/СНГ)

По умолчанию (`RF_CIS_ONLY=true`) сервис оставляет только руководителей, у которых локация из РФ или СНГ (страна либо крупный город из списка в `app/location.py`), и сохраняет записи с неизвестной (пустой) локацией. Фильтр работает до платного обогащения профилей, поэтому отсеянные люди не тратят запросы HarvestAPI. Отключить фильтр: `RF_CIS_ONLY=false`. Состояние фильтра входит в ключ слоя `leads:` (суффикс `:rf_cis`), поэтому отдельные режимы не смешиваются.

## Фоновые задачи (для больших выборок)

Синхронный запрос с `find_email=true` и большим `limit` может идти десятки секунд. Для таких случаев:

```bash
# 1. запустить, ответ 202 с job_id
curl -X POST -H "X-API-Key: ${SERVICE_API_KEY}" \
  'http://localhost:8000/api/v1/jobs?company=Sber&limit=50&find_email=true'

# 2. опрашивать статус: queued -> running -> done | failed
curl -H "X-API-Key: ${SERVICE_API_KEY}" 'http://localhost:8000/api/v1/jobs/<job_id>'

# 3. забрать результат в CSV, когда status=done
curl -H "X-API-Key: ${SERVICE_API_KEY}" 'http://localhost:8000/api/v1/jobs/<job_id>?format=csv' -o employees.csv
```

Задачи хранятся в Redis `JOB_TTL_SECONDS` (по умолчанию 24 часа). Задача выполняется в процессе сервиса: при перезапуске незавершённые задачи теряются (запросите заново). Нужен доступный Redis.

## Статусы и кэш

- `200`: результат поиска или кэш.
- `401`: заголовок `X-API-Key` отсутствует или неверен.
- `422`: некорректные параметры запроса.
- `402`: HarvestAPI сообщил о проблеме оплаты или лимита плана.
- `429`: лимит HarvestAPI не снялся после повторных попыток, либо превышен собственный лимит сервиса `RATE_LIMIT_PER_MINUTE` (заголовок `Retry-After`).
- `202`/`404`/`409`: создание задачи / задача не найдена или истекла / CSV запрошен до завершения задачи.
- `502`: ошибка/недоступность HarvestAPI или неожиданный ответ.
- `503`: Redis недоступен для `/health`. Сам поиск продолжает работать без кэша, если Redis временно недоступен.

Кэш Redis трёхслойный (см. выше): `comp:`, `leads:`, `prof_enrich:`, TTL 1 209 600 секунд (14 дней). Если Redis недоступен, поиск работает без кэша (платные вызовы повторяются).

## Конфигурация

Обязательные переменные: `SERVICE_API_KEY`, `HARVEST_API_KEY`. Заполните их в локальном `.env`. Ключ HarvestAPI передаётся только исходящему сервису в заголовке `X-API-Key`; ключи не логируются.

Параметры: `REDIS_URL`, `HARVEST_BASE_URL`, `CACHE_TTL_SECONDS`, `DEFAULT_LIMIT` (1–50, по умолчанию 5), `HARVEST_MAX_CONCURRENCY` (1–40, по тарифу HarvestAPI: Free 1, Starter 5, Basic 10, Pro 20, Business 40), `LEAD_MAX_PAGES` (1–100, по умолчанию 5 страниц lead-search), `RATE_LIMIT_PER_MINUTE` (запросов в минуту с одного IP, 0 — выключено; лимит в памяти процесса), `JOB_TTL_SECONDS`, `RF_CIS_ONLY` (по умолчанию `true` — только локации РФ/СНГ, неизвестные локации сохраняются), `HARVEST_MAX_RETRIES` (0–10), `RETRY_BASE_DELAY_SECONDS`, `RETRY_MAX_DELAY_SECONDS`, `CONNECT_TIMEOUT_SECONDS`, `READ_TIMEOUT_SECONDS`, `WRITE_TIMEOUT_SECONDS`, `POOL_TIMEOUT_SECONDS`, `REDIS_SOCKET_TIMEOUT_SECONDS`.

Текущий лимит параллельности — не более пяти запросов HarvestAPI на один процесс. Не запускайте несколько worker-процессов или реплик с лимитом 5 на одном аккаунте Starter без общего распределённого ограничителя: лимиты процесса суммируются. Docker запускает один worker.

## Локальная разработка и тесты

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
pytest -q
uvicorn app.main:app --reload
```

Живая проверка пайплайна без Redis и HTTP-сервера (тратит реальные запросы HarvestAPI):

```bash
python scripts/live_check.py "Яндекс" --limit 3 --save-raw
```

Скрипт печатает найденных руководителей и сохраняет сырые ответы (`company-search`, `lead-search`, `profile`) в `debug/` (в `.gitignore`).

Документация OpenAPI доступна на `http://localhost:8000/docs`.

## Реализация интеграции

Контракт сверен с документацией HarvestAPI (docs.harvestapi.io): базовый URL `https://api.harvestapi.io`, заголовок `X-API-Key`, эндпоинты `/linkedin/company-search`, `/linkedin/lead-search` (фильтры `currentCompanies`, `seniorityLevelIds`, `page`, `sessionId`, постраничность по `pagination.hasNextPage`) и `/linkedin/profile` (`query`, `findEmail=true`; параметры `url` и `main=true` отключают поиск email и не используются). Сервис выбирает до двух вариантов названия компании, ищет руководителей (уровни 130, 210, 220, 300, 310, 320), проверяет текущие позиции и листает страницы, пока не наберёт `limit` или не кончатся результаты (не больше `LEAD_MAX_PAGES`). Очередь HarvestAPI на аккаунте — 10 запросов, поэтому параллельность ограничена `HARVEST_MAX_CONCURRENCY`.

Ограничения, которые нельзя обойти на стороне сервиса:

- **Телефон.** HarvestAPI не отдаёт телефоны, поле `phone` всегда `null`.
- **Email.** LinkedIn не публикует email. Без `find_email=true` email берётся только из текста описания должности. С `find_email=true` HarvestAPI подбирает и проверяет адрес (платно, $0.02 за профиль, не для каждого профиля адрес находится). Найденные адреса могут быть помечены `status: "risky"` / `catchAllDomain: true` — сервис их возвращает, так как при отсутствии `deliverable: true` это лучший доступный вариант; учитывайте пометку при рассылке.
- Живой вызов с реальным ключом (18.12.2026, тариф Free) подтвердил формат полей и вскрыл особенности, учтённые в коде:
  - `location` в `lead-search` приходит объектом `{"linkedinText": "..."}` (не списком);
  - поиск email в `/linkedin/profile` работает только с `query` + `findEmail=true` **без** `main=true`: с `url` или с `main=true` запрос успешно возвращает профиль, но findEmail молча не выполняется (`linkedinProfileShort`, $0.004, `emails: []`/`null`);
  - с `query` + `findEmail=true` приходит `payments: ["linkedinProfileWithEmail"]`, $0.02; `emails` может быть `null` или `[]`, если адрес не найден, а найденные адреса могут не иметь поля `deliverable`, зато иметь `status: "risky"`, `catchAllDomain: true`, `qualityScore` — выбор учитывает оба формата;
  - поля `websites` в ответе профиля может не быть вовсе — тогда `website` и `telegram` из профиля остаются `null`;
  - `pagination` содержит `totalPages`/`totalElements` без `hasNextPage`;
  - стоимость: `company-search` — $0.004, `lead-search` — $0.10 за страницу (25 записей), `profile` с поиском email — $0.02;
  - задержка `lead-search` по крупной компании (Яндекс — 1549 записей, Авито — 627) составляет 12–16 с на один холодный запрос; в 2–5 с холодный запрос по большой компании не укладывается, повторные запросы обслуживаются из кэша.

Сервис обрабатывает только данные, возвращённые HarvestAPI. Перед использованием и хранением персональных контактных данных проверьте законность обработки, условия провайдера и правила доступа вашей организации. Не публикуйте ответы этого API без контроля доступа.
