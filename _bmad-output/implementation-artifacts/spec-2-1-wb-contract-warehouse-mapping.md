---
title: 'Story 2.1 — контракт WB, склад и mapping'
type: feature
created: 2026-12-03
status: done
route: dispatch
story_id: '2.1'
base_revision: d6c5227e7ea9b28cbbe0b6a8f90d0df25ab4f50f
baseline_commit: d6c5227e7ea9b28cbbe0b6a8f90d0df25ab4f50f
review_loop_iteration: 1
context:
  - '{project-root}/REQUIREMENTS.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-2-context.md'
---

<frozen-after-approval reason="утверждённые архитектура и эпик; пользователь разрешил Story 2.1 03.12.2026">

## Intent

**Проблема:** Валидный CSV содержит баркоды, тогда как WB принимает остатки для размера по `chrtId` и отдельному ID склада. Ошибка сопоставления может направить остаток не тому товару или складу.

**Подход:** Добавить строгий read-only каталог и проверку явно заданного склада, затем чистое сопоставление проверенных кандидатов в уникальные операции по `chrtId`. Подготовить точные методы записи/readback для следующей Story; в этой Story обращения выполняются только через fake transport.

## Boundaries & Constraints

**Всегда:** Использовать только настроенные essentq HTTPS hosts. Проверять настроенный `WB_WAREHOUSE_ID` по списку складов. Каталог целиком валиден до применения; кэшировать только полный каталог на `MAPPING_TTL_SECONDS`. Сопоставлять строковые `sizes[].skus[]` с `sizes[].chrtID`; сохранять исходные строки. Пакеты — 1–1000.

**Никогда:** Не выбирать первый/другой склад, не использовать частичный или просроченный каталог, не подменять `chrtId` баркодом/SKU и не переключать host. Не добавлять API для карточек, складов или заказов. Не выполнять реальные запросы и не подключать синхронизацию к CLI.

| Сценарий | Вход | Результат | Ошибка |
|---|---|---|---|
| Склад найден | Настроенный ID есть в полном ответе | Используется только этот ID | — |
| Склад отсутствует/повторён | Некорректный список | Операции остановлены | Без автоматического выбора |
| Каталог завершён | Все страницы и схемы полны | Только полный mapping помещается в TTL-кэш | — |
| Курсор/схема нарушены | Повтор или пропуск обязательных полей | Ни mapping, ни кэш не публикуются | Без частичного fallback |
| Barcode отсутствует/неоднозначен | 0 или >1 разных `chrtID` | Кандидат пропускается с причиной | Остальные однозначные цели остаются |
| Алиасы размера | Несколько barcode у одного `chrtID` | Равные количества схлопываются; разные — вся цель исключена | Все исходные строки сохранены |
| Пакет границы | 1–1000 / 0 или 1001 записей | Точное тело API / отказ до запроса | Никакого усечения |

</frozen-after-approval>

## Code Map

- `settings.py`: уже проверяет разрешённые base URLs, явный positive warehouse ID, `batch_size ≤ 1000` и `mapping_ttl`; сохранить ограничения.
- `adapters/http.py`: HTTPX factory сейчас запрещает сеть по умолчанию и в dry-run, допускает только fake transport; разделить Content и Marketplace clients без ослабления default.
- `domain/csv_rules.py`: `Candidate` содержит нормализованный string barcode, quantity, raw values и номера строк; использовать как вход mapper.
- `safety.py`: общий `Redactor`; исключения API должны возвращать только безопасный код/статус, не body/headers.
- `tests/conftest.py`, `tests/test_http.py`: сетевой guard и тестовые соглашения; оставить guard активным.

## Tasks & Acceptance

**Execution:**
- [x] `src/wb_stock_sync/adapters/http.py` — клиенты по двум настроенным host, `Authorization`, запрет redirects, mock-only/disabled defaults.
- [x] `src/wb_stock_sync/adapters/wb.py` — allowlist GET warehouses, POST cards/list, PUT stocks и POST stocks; строгие схемы, пагинация, полный TTL cache, явная проверка warehouse, безопасные ошибки.
- [x] `src/wb_stock_sync/domain/mapping.py` — pure mapping barcode→множество `chrtID`; причины unknown/ambiguous и группировка алиасов.
- [x] `tests/test_wb.py`, `tests/test_mapping.py` — fake transport, schema/pagination/cache/warehouse/payload/host/redirect, aliases, границы и секреты.
- [x] BMAD status и `docs/DEVELOPMENT_LOG.md` — обновить только по фактическому итоговому состоянию.

**Acceptance Criteria:**
- Given валидный Content каталог, when запрос охватывает несколько страниц, then используется cursor `updatedAt`+`nmID`, `total < limit` завершает обход, а итоговый mapping публикуется только после полной схемы.
- Given повтор cursor, неполное/неверное поле или ошибка HTTP, when каталог читается, then операция завершается безопасной ошибкой без частичного/просроченного mapping.
- Given активный TTL cache, when все barcodes известны, then Content API не вызывается; при cache miss выполняется не более одного полного refresh на один resolve.
- Given один barcode связан с 0/>1 размерами или alias количества различаются, when кандидаты сопоставляются, then спорные строки исключены с кодом причины.
- Given однозначный warehouse и mapper output, when API methods вызываются с mock, then host/method/path и JSON совпадают с контрактом; PUT использует `stocks[{chrtId, amount}]`, readback — `chrtIds`, оба не более 1000.
- Given DRY_RUN или неизвестный route/schema, when создаётся клиент/выполняется запрос, then запрос блокируется; тесты не открывают внешние сокеты, секреты отсутствуют в ошибках.

## Implementation Notes

- Добавлены раздельные клиенты для настроенных Content и Marketplace hosts. Default остаётся offline, DRY_RUN блокирует даже MockTransport; live transport требует одновременно DRY_RUN=false и явного allow_network=True. Все публичные методы WBApi ограничены allowlist; redirects/proxy env выключены.
- Реализованы проверка уникального warehouse id, полный cursor обход Content cards/list с защитой от цикла/неполной схемы, immutable barcode index и TTL cache. Cache miss при живом кэше вызывает один refresh на resolve; сбой refresh не возвращает частичный результат.
- Domain mapper сохраняет исходные поля и строки, пропускает неизвестные/неоднозначные barcodes, группирует равные алиасы одного chrtId и исключает конфликтующие группы. Payload использует только chrtId/amount и chrtIds, размер ограничен настройкой до 1000.
- Проверки после triage: 240 pytest passed; Ruff check и format check passed; strict mypy passed (12 source files). Все API-проверки используют MockTransport и системный socket guard; реальных API-запросов не было.
- Совместимость публичной схемы с essentq-хостами не подтверждена; реальный read-only preflight остаётся отложенным до отдельного разрешения.
## Spec Change Log

- 2026-12-04: Реализация завершена, findings triaged; статус переведён в done без изменения требований.

## Review Triage Log

- `wb.py:135-157` — **confirmed/fixed**: stock write теперь требует успешной проверки настроенного warehouse в текущем клиенте; добавлен тест, блокирующий запись до проверки.
- `wb.py:159-185` — **confirmed/fixed**: readback отклоняет повторные и незапрошенные `chrtId`; добавлены fake-response тесты.
- `mapping.py:53-58` — **confirmed/fixed**: каталог с пробельным SKU теперь отклоняется вместо нормализации значения; добавлен schema regression test.
- `wb.py:305-328` — **confirmed/fixed**: route allowlist валидирует вложенные payload, диапазон и уникальность идентификаторов до отправки; добавлен блокирующий тест.
- Устаревший текст DEVELOPMENT_LOG — **not a defect**: процитированный раздел датирован этапом согласования и описывает состояние на эту дату; новая запись фиксирует завершение.
- `planning-status.yaml` — **confirmed/fixed**: next_action и Story 2.1 state отражают выполнение и review.
- `sprint-status.yaml` — **confirmed/fixed**: статус Story 2.1 переведён в review по шагу 5 BMAD.
- Frozen-after-approval при in-review — **not a defect** на момент ревью: frozen относится к требованиям, in-review — к реализации; после завершения Story статус спеки переведён в done.

## Design Notes

В публичной схеме Content поле называется `chrtID`, а в Marketplace payload — `chrtId`; barcode находится в `sizes[].skus[]`. Карточки читаются через POST с `settings.cursor.limit=100`, сортировкой по возрастанию и `filter.withPhoto=-1`; warehouse — GET и его ID приходит как `id`. Запись остатков — PUT `stocks`, чтение — POST `chrtIds`. Сверить публичные источники можно в [WB cards/list](https://dev.wildberries.ru/en/docs/openapi/item-management) и [WB inventory guide](https://dev.wildberries.ru/knowledge-base/articles/01a222aa-0e0f-79f2-97d3-00bbfbb400ca). Совместимость essentq-хостов остаётся неподтверждённой до отдельно разрешённого read-only preflight; неизвестная схема останавливает работу.

## Verification

**Commands:**
- `uv run --locked --offline pytest` — 240 passed; без внешней сети.
- `uv run --locked --offline ruff check .` и `uv run --locked --offline ruff format --check .` — без ошибок.
- `uv run --locked --offline mypy src` — strict typing без ошибок (12 source files).
