---
title: 'Story 3.1 — одна страница мониторинга'
type: feature
created: '2026-12-04'
status: done
route: dispatch
story_id: '3.1'
base_revision: 822a9d91073d0a43707ef919759ed116c8836990
baseline_commit: 822a9d91073d0a43707ef919759ed116c8836990
review_loop_iteration: 1
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
---

<frozen-after-approval reason="Ожидает согласования Story 3.1 spec">

## Intent

**Problem:** Результат прохода, причины пропусков и состояние входного файла сейчас доступны только через CLI/БД; режим `monitor` ещё не работает.

**Approach:** Добавить локальную страницу мониторинга, которая показывает сохранённые результаты и состояние CSV, не запуская синхронизацию. Обновить инструкции и описание конфигурации с учётом фактического поведения проекта.

## Boundaries & Constraints

**Always:** Web доступен только на `127.0.0.1`, принимает только GET и читает историю без миграций/восстановления/создания БД. Пустое состояние корректно показывается, если истории ещё нет. HTML экранирует данные. Пагинация ограничена 100 проблемами; на странице видны последние 20 запусков. Статусы и счётчики подписаны текстом; `sent` и `confirmed` разделены. Missing/stale banner содержит текст. Страница обновляется раз в 5 секунд.

**Never:** Не запускать scheduler или WB-запросы из monitor/GET. Не добавлять write-формы, API для изменения данных, токен или секреты в HTML. Не bind-иться на внешние интерфейсы. Не выполнять браузерную автоматизацию; визуальную приёмку делает пользователь.

## I/O & Edge-Case Matrix

| Сценарий | Вход / состояние | Ожидаемое поведение | Ошибка |
|---|---|---|---|
| Пустая история | БД отсутствует или запусков нет | Показано пустое состояние без создания/изменения БД | Сбой чтения показывается безопасным сообщением |
| Запуск с проблемами | Сохранён run и много issues | Показаны счётчики и страница из максимум 100 проблем с исходными полями | Неверная/отрицательная страница нормализуется безопасно |
| Вредоносный текст | HTML в CSV-поле или причине | Текст отображён экранированно | Нет выполнения разметки/скрипта |
| Нет или старый CSV | Файла нет / mtime за порогом | Видимый текстовый missing/stale banner | Ошибка доступа не раскрывает системные детали |

</frozen-after-approval>

## Code Map

- `src/wb_stock_sync/cli.py`, `settings.py`: `monitor` уже допустим, но CLI сообщает, что он не реализован; настройки читаются из `os.environ`, `.env` не загружается.
- `src/wb_stock_sync/adapters/repository.py`: `history`, `get_run`, `get_issues`; конструктор изменяет SQLite и восстанавливает interrupted, поэтому Web нужен отдельный строго read-only путь. Для issues нужны count и bounded LIMIT/OFFSET.
- `src/wb_stock_sync/adapters/files.py`: проверенная семантика времени файла; монитор должен отображать missing/stale без чтения/изменения CSV.
- `src/wb_stock_sync/safety.py`: существующий redactor для безопасного текста.
- `solution-design.md`, Epic 3 и `REQUIREMENTS.md` FR-12: утверждённые состояния, поля, лимиты и UX.
- `README.md`, `.env.example`, `.gitignore`, `docs/SUBMISSION.md`: README противоречиво описывает `.env.example`; настроек через `.env` приложение не читает. Удалить вводящий в заблуждение шаблон, описать параметры и процессный ввод токена в документации.

## Tasks & Acceptance

**Execution:**
- [x] `src/wb_stock_sync/adapters/repository.py` — добавить ограниченное чтение страниц issues и историю для read-only monitor без миграций, WAL, recovery или создания файла БД.
- [x] `src/wb_stock_sync/web.py`, `templates/monitor.html` — реализовать FastAPI GET-страницу с пустым/ошибочным состоянием, статусом CSV, текущим/последним run, счётчиками ошибок API, проблемами и историей; включить autoescape и фиксированный loopback bind.
- [x] `src/wb_stock_sync/cli.py`, `pyproject.toml`, `uv.lock` — подключить `MODE=monitor` как отдельный серверный режим без scheduler; закрепить runtime зависимости.
- [x] `tests/` — покрыть тестовым клиентом состояния, границы пагинации, XSS, host binding, неизменность SQLite, отсутствие сети/синхронизации на GET и monitor; отвязать CLI smoke из `tests/test_cli.py` от `.env.example`.
- [x] `README.md`, `docs/CONFIGURATION.md`, `docs/SUBMISSION.md`, architecture/epics docs, `.env.example`, `.gitignore` — описать актуальный запуск и process-scoped `WB_TOKEN`; удалить ненужный шаблон и устаревшие указания, в том числе Story 1.1 config AC в `epics.md`, не менять исторические записи завершённых Stories.
- [x] `docs/DEVELOPMENT_LOG.md`, sprint/planning status — записать фактически выполненные проверки, ожидание ручной UI-приёмки и следующий шаг.

**Acceptance Criteria:**
- Given отсутствующая или пустая история, when оператор открывает monitor, then видит пустое состояние, а существующие файлы/БД не создаются и не меняются.
- Given история с run, issues и HTTP-событиями, when оператор открывает страницу и листает проблемы, then видит последние 20 запусков и до 100 исходных проблем за страницу, включая отдельные sent/confirmed, ошибки API и current run.
- Given отсутствующий, устаревший или актуальный CSV, when открывается страница, then состояние файла показано текстовым banner без WB-вызовов.
- Given CSV-поля с HTML, when рендерится таблица, then разметка экранирована и не исполняется.
- Given `MODE=monitor`, when запускается CLI/делается GET/автообновление, then сервер слушает только `127.0.0.1`; нет scheduler, PUT, token в HTML и изменений истории.
- Given локальный safe dry-run, when пользователь запускает приложение без `WB_TOKEN`, then документация содержит точную PowerShell-команду; токен нужен только для будущего явно разрешённого сетевого прохода и хранится в переменной среды текущего процесса, а не в `.env`/репозитории.

## Implementation Notes

- Добавлен отдельный `ReadOnlyRepository`: закрытую SQLite-БД открывает через `immutable=1`; при наличии WAL использует `mode=ro`, чтобы не игнорировать незаписанные данные WAL. Запросы ограничивают историю 20 запусками и issues 100 строками, отдельно считают ошибки API и находят последний завершённый запуск; миграции и recovery не запускаются.
- `MODE=monitor` поднимает Uvicorn только на `127.0.0.1:8000`; OpenAPI/docs отключены, маршрут только GET, HTML имеет autoescape, no-store и nosniff.
- Параметры и токен описаны в `docs/CONFIGURATION.md`; приложение не загружает `.env`, `.env.example` удалён. Токен остаётся только в среде процесса и памяти приложения.
- Зафиксированы runtime FastAPI/Jinja2/Uvicorn и test-only `httpx2`; wheel и sdist включают `monitor.html`.

## Spec Change Log

- 04.12.2026 — пользователь утвердил spec и продолжение реализации; frozen intent сохранён. Все задачи выполнены, независимое ревью начато.
- 04.12.2026 — пользователь подтвердил ручную визуальную приёмку и сообщил о merge в `main`; Story завершена.

## Review Triage Log

- Blind Hunter: критерий упоминал HTTP-события, но ошибки API не отображались — **patch**: добавлен ограниченный count HTTP 4xx/5xx и событий с `reason_code`, показан подписанный счётчик.
- Blind Hunter: последний завершённый проход мог выпадать за окно истории — **patch**: отдельный запрос последнего завершённого запуска с детерминированной сортировкой.
- Blind Hunter: неизвестный `run_id` показывал историю без пояснения — **patch**: добавлено сообщение и ссылка на актуальную историю.
- Blind Hunter: доступный по метаданным, но нечитаемый CSV считался актуальным — **patch**: проверяется возможность открыть файл без чтения содержимого.
- Blind Hunter: ошибка `PRAGMA user_version` могла оставлять соединение открытым — **patch**: соединение закрывается при ошибке инициализации; добавлен тест.
- Blind Hunter / Verification Gap: описание распространения токена было неточным, не проверялось его отсутствие в HTML — **patch**: документация уточнена, добавлена проверка с sentinel-токеном.
- Blind Hunter: пример реального прохода не очищал токен при ошибке и не показывал полную настройку — **patch**: PowerShell-команда обёрнута в `try/finally` и содержит режим, склад, CSV и запуск; сетевой проход не выполнялся.
- Blind Hunter: карточки статистики могли слиться на узком экране — **patch**: подписи вынесены в отдельные элементы с отступом.
- Blind Hunter: сортировка истории имела только `started_at` — **patch**: добавлен вторичный ключ `id`.
- Edge Case Hunter: ошибка доступа к файлу БД могла отображаться как пустая история — **patch**: ошибки `stat` и неверный тип пути показывают безопасное состояние недоступности.
- Edge Case Hunter: `immutable=1` игнорировал WAL при отсутствующем `-shm` — **patch**: наличие WAL переключает подключение в `mode=ro`, даже если sidecar shared-memory отсутствует; добавлен тест стратегии.
- Acceptance Auditor: FR-12 требует число ошибок API — **patch**; учтено вместе с finding Blind Hunter.

## Verification

**Commands:**
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline pytest` — **295 passed**; сеть закрыта/fake transports, локальный TestClient запускался с разрешённым loopback.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline ruff check .` — без ошибок.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline ruff format --check .` — без форматирования.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline mypy src` — strict typing без ошибок.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" build` — wheel и sdist собраны; шаблон есть в обоих пакетах, `.env.example` отсутствует.

**Manual checks:** пользователь открывает localhost после fake once и проверяет пустое состояние, успешный/частичный run, missing/stale banner и полную таблицу проблем. Статус остаётся ожидается до подтверждения пользователя.
