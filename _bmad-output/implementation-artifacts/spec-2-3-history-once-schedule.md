---
title: 'Story 2.3 — история, однократный проход и расписание'
type: feature
created: 2026-12-04
status: done
route: dispatch
story_id: '2.3'
base_revision: 95b03e256029ec2da2ffa8d7303cd0233545b59f
baseline_commit: 95b03e256029ec2da2ffa8d7303cd0233545b59f
review_loop_iteration: 0
context:
  - '{project-root}/REQUIREMENTS.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-2-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-2-2-limited-stock-delivery.md'
---

<frozen-after-approval reason="Ожидает согласования Story 2.3 spec">

## Intent

**Problem:** Однократный и периодический режимы пока не выполняют синхронизацию, не сохраняют результаты и не защищены от второго процесса или прохода.

**Approach:** Добавить единый orchestrator с историей в локальной SQLite, безопасным завершением прохода и запускаемым once/periodic scheduler. CLI и scheduler используют один код обработки; историю можно читать позже без повторной отправки.

## Boundaries & Constraints

**Always:** Использовать проверенный снимок и существующие CSV, mapping, WBApi и StockDelivery. Только настроенные hosts и разрешённые записи остатков. `DRY_RUN=true` не создаёт WB-запросов и сохраняет явный dry-run статус/ноль подтверждений. OS-lock защищает процесс, asyncio-lock — проход; scheduler пропускает занятые тики без очереди. Orchestrator единолично меняет repository. При перезапуске старые `running` переходят в `interrupted` без replay. Ошибка SQLite запрещает начинать новые PUT. История сохраняет run, items, issues и безопасные HTTP events; retries не увеличивают счётчик уникальных отправленных товаров. Секреты очищаются перед логированием; журнал ротируется.

**Never:** Не выполнять реальные API-запросы во время разработки и автоматических тестов. Не добавлять API для карточек, складов или заказов. Не делать replay после crash. Не удалять незавершённые run ради retention. Не реализовывать Web/UI и HTML monitor — это Story 3.1. Не читать `.env` напрямую и не выводить секреты.

## I/O & Edge-Case Matrix

| Сценарий | Вход / состояние | Ожидаемое поведение | Ошибка |
|---|---|---|---|
| Once | свежий CSV, `MODE=once` | один persisted run, сводка, exit code по итоговому статусу; процесс завершается | пропуски/unconfirmed → partial code |
| Periodic | `MODE=periodic` | немедленный первый проход, затем тики по интервалу; занятый тик пропущен | ошибка одного run сохраняется и не ломает scheduler |
| Двойной запуск | другой процесс уже держит lock | второй процесс не пишет и завершается безопасным blocked code | причина `already_running` |
| Crash recovery | в БД остались `running` runs | пометить `interrupted`; не повторять операции | причина восстановления сохранена |
| SQLite write failure | ошибка сохранения во время прохода | остановить новые PUT и завершить безопасной infrastructure ошибкой | доступные результаты/причина сохранены насколько возможно |
| Dry run | `DRY_RUN=true` | сохранить отчёт прохода, явно пометить simulation, confirmed=0 | ни одного вызова Content/Marketplace |
| Retention | более 100 завершённых run | удалить только самые старые завершённые и связанные строки | `running`/`interrupted` не удаляются |
| Secret in HTTP data | заголовок/тело/ошибка с токеном | сохранить очищенное JSON событие/лог с truncation по лимиту | сырой секрет нигде не остаётся |

</frozen-after-approval>

## Code Map

- `settings.py`: уже содержит `MODE`, `DRY_RUN`, paths, интервал, deadlines, лимиты и таймауты; не вводить вторые источники настроек.
- `cli.py`, `__main__.py`: сейчас только конфигурация и offline `--check-csv`; добавить безопасный once/periodic путь, JSON итог и exit codes, оставить `--check-csv` совместимым.
- `adapters/files.py`, `domain/csv_rules.py`, `domain/mapping.py`: неизменяемый snapshot, typed CSV report и pure mapping; использовать существующие структуры и причины.
- `adapters/wb.py`, `application/delivery.py`: общий `_request` для безопасного HTTP event sink; delivery уже даёт per-chrtId состояния/attempts, bounded retry и readback.
- `safety.py`: применять `Redactor` до логов/DB событий; не сохранять сырой request/response или exception.
- `pyproject.toml`: SQLite доступен через stdlib, новые runtime зависимости пока не требуются. QA запускается через зафиксированные uv/pytest/Ruff/mypy команды.
- `tests/conftest.py`, `tests/subprocess_guard/sitecustomize.py`: сеть заблокирована; интеграции только fake transport. Тесты обычно запускаются через `asyncio.run`.
- `README.md`, `docs/DEVELOPMENT_LOG.md`, planning/sprint status: обновить команды, фактическое состояние и ручную проверку.

## Tasks & Acceptance

**Execution:**
- [x] `adapters/repository.py` — версионируемая SQLite схема, FK, транзакционные методы, run/item/issue/event запись и retention без удаления незавершённых run.
- [x] `application/sync.py`, `application/scheduler.py`, `adapters/process_lock.py` — orchestrator, восстановление interrupted, process/run locks, once и periodic с пропуском busy ticks; ошибки repository блокируют следующие PUT.
- [x] `adapters/wb.py`, `adapters/logging.py` — отправка очищенных HTTP событий в repository/rotating JSON log без query, credentials или сырого секрета.
- [x] `cli.py`, `tests/` — подключить once/periodic и exit codes; покрыть dry-run, temp DB/FK/migration/retention, crash recovery, concurrency, subprocess once, scheduler fake clock, SQLite failure и secret redaction.
- [x] `README.md`, `docs/DEVELOPMENT_LOG.md`, BMAD statuses — описать запуск, режимы, fake run, проверки и ручную проверку пользователя.

**Acceptance Criteria:**
- Given валидный или частично ошибочный вход, when выполняется once, then один run и связанные items/issues/events сохраняются транзакционно; итог содержит согласованные счётчики и статус, а процесс завершается без второго прохода.
- Given periodic mode, when scheduler запускается, then первый проход начинается сразу и subsequent ticks следуют `SYNC_INTERVAL_SECONDS`; занятой тик пропускается без очереди, исключения одного прохода не создают безостановочный цикл.
- Given другой активный процесс или проход, when запускается ещё один, then OS-lock/asyncio-lock исключают конкурирующую синхронизацию без PUT.
- Given перезапуск с `running` rows, when repository открывается, then старые run становятся `interrupted` и их PUT не воспроизводятся.
- Given ошибка БД до следующей записи, when orchestrator получает её, then новые PUT не начинаются; уже отправленные результаты не выдаются за confirmed без readback.
- Given dry-run, when once/periodic проходит обработку, then run явно помечен `dry_run`, confirmed=0, сеть не вызывается; вывод отделяет simulation от реального WB mapping.
- Given секрет в HTTP header/body/exception, when event и log сохраняются, then оригинал отсутствует в SQLite/файлах; rotation ограничена 5×5 МБ и большие тела отмечены truncation.
- Given более 100 завершённых исторических run, when retention применяется, then удаляются только старые завершённые run с dependent rows; незавершённая история остаётся.

## Implementation Notes

- 04.12.2026 пользователь согласовал Story-specific spec. Текст `frozen-after-approval` сохраняет checkpoint-метку, проставленную до ответа, и намерение из этого блока после согласования не менялось.
- SQLite repository создаёт FK-схему и проверяет `user_version`; транзакции короткие, методы не удерживают их во время HTTP. На старте под process lock восстанавливаются старые run; retention удаляет только завершённые записи и каскадные dependents.
- Fake dry-run присваивает временные последовательные ID только для симуляции, помечает позиции `simulated`, хранит ноль sent/confirmed и не создаёт WBApi. Реальный проход доступен только при `DRY_RUN=false`; тесты используют MockTransport.
- Callback перед каждым фактическим PUT транзакционно записывает уникальные sent IDs/attempts. Ошибка event или send persistence устанавливает storage failure и не допускает следующий PUT. Каждое HTTP событие собирается в allowlisted форме до persistence/logging; body ограничен 1 МБ, JSONL rotation — 5×5 МБ.
- `StockOperation.source_rows` сохраняет точную связь barcode↔номер строки для `item_rows`; отдельно хранить несопоставленные массивы строк и barcode не нужно.

## Spec Change Log

- 04.12.2026 — пользователь согласовал Story 2.3 spec после checkpoint. Реализация сохраняет границы no replay, fake dry-run и сетевую изоляцию; frozen marker оставлен неизменным по workflow.

## Review Triage Log

- **Blind Hunter — medium / patch:** Команда реального запуска не задавала `STOCKS_FILE_PATH` и могла прочитать bundled sample вместо проверенной выгрузки; README теперь явно передаёт путь и предупреждает, что default — sample.
- **Blind Hunter — low / patch:** JSON/exit code показывали partial пропуски как `dry_run` + code 2 без пояснения; статус сохраняет simulation, code 2 и `skipped_rows` показывают частичный результат, README теперь объясняет это сочетание.
- **Blind Hunter — medium / patch:** HTTP event записывал только часть response headers и не allowlisted request headers; добавлены очищенные `accept`, `content-type`, `user-agent`, безопасные response headers и тест на исключение Authorization.
- **Blind Hunter — medium / patch; Edge Case Hunter — medium / patch (та же причина):** `backupCount=5` допускал active log плюс пять архивов; установлен backupCount=4, то есть максимум пять файлов по 5 МБ; тест проверяет предел.
- **Blind Hunter — low / patch:** CLI summary не содержал режима; добавлено поле `mode` и проверка periodic summary.
- **Blind Hunter — medium / patch:** В CLI не было способа читать прошлые run без запуска sync; добавлена offline-команда `--history`, которая берёт process lock и возвращает последние 100 строк истории.
- **Blind Hunter — medium / patch:** Любой `OSError` от lock ошибочно считался вторым процессом; теперь `already_running` выдаётся только для кодов конфликта, другие ошибки файловой системы остаются инфраструктурными; добавлен тест.
- **Blind Hunter — false / rejected:** Текст замороженной checkpoint-метки сохранён намеренно; frontmatter отражает актуальный `in-review`, а пояснение и Spec Change Log фиксируют согласование 04.12 и причину неизменности маркера. Правило review запрещает менять frozen block.
- **Blind Hunter — false / rejected:** В очищенном response body могут оставаться обычные SKU/данные карточек; FR-11 прямо требует технический журнал с телом ответа, а текущий Redactor удаляет токены и секретные поля. Требования не называют обычные товарные поля секретами.
- **Blind Hunter — false / rejected:** Новая БД имеет `user_version=0`, и тест проверяет её миграцию к схеме 1 с foreign keys; предыдущих production schema версий ещё нет. Дополнительно тестируется безопасный отказ для более новой версии.
- **Edge Case Hunter — medium / patch:** Неожиданное исключение callback могло остановить periodic loop; scheduler теперь пишет только безопасный фиксированный reason и продолжает следующий тик; добавлен fake-clock test.
- **Edge Case Hunter — medium / patch:** Пустой dry-run сохранял `blocked`, хотя матрица требует явный simulation status; теперь run получает `dry_run` и reason `no_candidates`, exit code остаётся 3; добавлен тест.
- **Verification Gap Reviewer — medium / patch:** Не было end-to-end проверки CLI periodic dispatch и persistence режима; bounded scheduler test вызывает путь CLI и проверяет JSON и SQLite mode=`periodic`.

**Группировка и итог:** подтверждённые дефекты с маршрутом patch исправлены и перепроверены. Ни `intent_gap`, ни `bad_spec`, ни deferred findings не осталось. Фальшивых требований к маскированию обычного товара и переписыванию frozen marker не добавляли.

## Design Notes

Все request/response события проходят через один HTTP adapter и очищаются до любого persistence или log output. SQLite не удерживает транзакцию во время HTTP; состояние до/после внешней записи сохраняется короткими транзакциями, чтобы ошибка записи БД останавливала следующие вызовы.

## Verification

**Commands:**
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline pytest` — **281 passed**, внешняя сеть заблокирована.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline ruff check .` и `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline ruff format --check .` — без ошибок.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline mypy src` — strict typing без ошибок (20 source files).

**Manual checks:** пользователь запускает fake dry-run once; ожидается ровно один сохранённый dry-run run, ноль confirmed и отсутствие сетевого вызова. Ручная проверка ожидается до подтверждения пользователя.
