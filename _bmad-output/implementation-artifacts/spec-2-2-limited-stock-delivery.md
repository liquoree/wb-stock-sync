---
title: 'Story 2.2 — ограниченная доставка остатков с проверкой результата'
type: feature
created: 2026-12-04
status: done
route: dispatch
story_id: '2.2'
base_revision: b85dc35034a1e7c6fff270eaa9dc123f38117de9
baseline_commit: b85dc35034a1e7c6fff270eaa9dc123f38117de9
review_loop_iteration: 0
context:
  - '{project-root}/REQUIREMENTS.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-2-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-2-1-wb-contract-warehouse-mapping.md'
---

<frozen-after-approval reason="объём Story 2.2 согласован в Epic 2 и пользователь дал зелёный свет реализации 04.12.2026">

## Intent

**Проблема:** HTTP-успех не доказывает, что остаток сохранён; повторы потерянного ответа могут скрыть частичный результат, а длительные ожидания позволяют исходному снимку устареть.

**Подход:** Добавить bounded async delivery поверх WBApi: общий Marketplace и отдельный Content rate limiter, до 20 worker-ов, ограниченные retries с deadline, readback каждого `chrtId` и проверка снимка непосредственно перед каждой PUT-записью.

## Boundaries & Constraints

**Всегда:** Использовать только текущие `Settings`: интервалы Marketplace/Content, максимум 20 параллельных операций, до 3 попыток и общий `RUN_DEADLINE_SECONDS`. Сначала подтвердить склад через WBApi. Каждый результат называть `confirmed` только при точном совпадении ожидаемого и прочитанного количества. После сетевого сбоя/5xx PUT сначала читать остатки; повторно записывать только несовпавшие цели и только после свежей проверки файла. `Retry-After` поддерживает секунды и HTTP-date; 429 создаёт общую паузу для всех Marketplace запросов данного клиента. Ретраи применяются к отдельному пакету/цели, без автоматического replay всего файла.

**Никогда:** Не обходить лимиты, не использовать случайные хосты, не повторять постоянные 4xx, не продолжать новые записи после 401/403, не считать 204 подтверждением, не писать после изменения/старения снимка. Не подключать синхронизацию к CLI в этой Story и не выполнять реальные запросы.

| Сценарий | Вход / состояние | Ожидаемое поведение | Ошибка |
|---|---|---|---|
| Успех | PUT 204, readback совпадает | Цель `confirmed`, expected/observed указаны | — |
| Потерянный ответ | Сетевой сбой/5xx после PUT | Сначала readback; совпавшие цели не отправлять повторно | До deadline и лимита попыток |
| Нет применения | 204, readback отличается | `unconfirmed`; новых PUT по этой цели нет | Код причины сохранён |
| Rate limit | 429 с Retry-After seconds/date | Общая Marketplace пауза; ограниченный повтор | Если ожидание не помещается в deadline — остановить |
| Постоянная ошибка | 4xx кроме 408/429 | Не повторять пакет; независимые пакеты продолжаются | 401/403 останавливает все новые записи |
| Частичный пакет | Часть chrtId прочиталась с ожидаемым значением | Совпавшие confirmed; retry только остальных после проверки снимка | Неизвестный остаток — `unknown`/`unconfirmed` |
| Изменение источника | Снимок изменён или устарел во время ожидания | Перед PUT повторно проверить; прекратить последующие записи | Незатронутые цели skipped с причиной |
| Deadline | Общий срок исчерпан | Не начинать новые запросы; сохранить фактические item states | Оставшиеся цели unknown с причиной deadline |

</frozen-after-approval>

## Code Map

- `settings.py`: уже содержит `max_concurrency ≤ 20`, интервалы 1 с, `max_attempts ≤ 3`, deadline и HTTP timeouts; не добавлять новые настройки без нужды.
- `adapters/wb.py`: `WBApi._request` — единая точка всех allowlisted Content/Marketplace calls; оборачивает ошибки безопасным `WBApiError`. `update_stocks` и `read_stocks` принимают операции/цели и уже валидируют warehouse и payload. Общий limiter должен стоять здесь, чтобы также покрыть проверку склада.
- `adapters/files.py`: `Snapshot` и `assert_snapshot_current` сравнивают fingerprint и свежесть; вызывать перед каждым фактическим PUT после ожидания limiter/backoff.
- `domain/mapping.py`: `StockOperation` несёт `chrt_id`, `quantity`, исходные barcodes/строки; использовать неизменяемые входные операции и формировать результаты доставки отдельно.
- `tests/test_wb.py`, `tests/conftest.py`: существующие MockTransport и системный socket guard; расширить без ослабления guard. Временные проверки использовать fake clock/sleep.
- `README.md`: обновить верхний статус и описание реализации; CLI остаётся offline и sync не запускает до Story 2.3.

## Tasks & Acceptance

**Execution:**
- [x] `adapters/rate_limit.py`, `adapters/wb.py` — общий per-client limiter для всех Marketplace calls и отдельный Content limiter; shared 429 cooldown; parse Retry-After seconds/date без сохранения raw headers.
- [x] `application/delivery.py` — bounded async workers, deadline-aware retries, safe lost-PUT readback, freshness guard перед записью, типизированный итог по chrtId.
- [x] `tests/test_delivery.py`, `tests/test_wb.py` — fake clock/transport для параллельности, интервальных границ, 429, network/5xx, permanent/auth 4xx, readback, частичного пакета, deadline и stale snapshot.
- [x] `README.md`, BMAD status и `docs/DEVELOPMENT_LOG.md` — отразить реализованные возможности и границы текущего CLI по факту.

**Acceptance Criteria:**
- Given несколько конкурентных вызовов, when они используют один WBApi, then общий Marketplace limiter разделяет GET/PUT/readback, Content limiter независим, параллельные workers не превышают 20, burst = 1 и ожидания проверяемы fake clock.
- Given временная ошибка, 429, 5xx или сеть, when retry возможен, then операции ограничены `max_attempts` и общим deadline, Retry-After соблюдается, а permanent 4xx не зацикливаются.
- Given PUT 204 или потерянный ответ, when delivery завершает обработку, then каждый `chrtId` получает состояние только по readback; при неопределённом исходе перед повторной записью сначала выполняется readback.
- Given частичный пакет/401/403, when API сообщает ошибку, then confirmed элементы остаются confirmed, независимые постоянные ошибки локализуются по пакету, auth error прекращает новые PUT и результаты сохраняют причину.
- Given пауза limiter/backoff, when файл изменился или устарел, then следующий PUT не отправляется; ни один тест не открывает внешнюю сеть, CLI не активирует live delivery.

## Implementation Notes

- Добавлены раздельные асинхронные лимитеры на одном WBApi клиенте: общий Marketplace start interval/cooldown и отдельный Content interval; 429 расширяет паузу для всех ожидающих вызовов соответствующего API. `Retry-After` разбирается как секунды или HTTP-date, raw header в ошибке не сохраняется.
- `StockDelivery` подтверждает каждую цель по readback, ограничивает пачки и параллельные workers настройками, ограничивает повторные операции общим monotonic deadline. Неизвестный ответ PUT сначала сверяется чтением; совпавшие размеры не повторяются, несовпавшие перед новым PUT проходят свежесть/snapshot guard.
- Временные ошибки проверки склада тоже повторяются ограниченно; постоянный не-auth 4xx после PUT проверяется readback, чтобы распознать применившиеся элементы внутри частичного пакета. Для 204 readback polling повторяется до лимита попыток без повторной записи.
- После 204 несовпадение остаётся `unconfirmed` без повторного PUT. Permanent 4xx помечает пакет rejected; 401/403 прекращает новые записи. Результат несёт expected/observed, число PUT попыток, item state и безопасный reason code.
- Delivery не подключён к CLI и не разрешает сеть сам; все проверки используют MockTransport/fake clock.

## Spec Change Log

## Review Triage Log

- `application/delivery.py:95-102` — **confirmed/patch fixed** (blind-hunter): warehouse preflight 401/403 сохранял общий `http_error`; теперь blocked report показывает `authorization_error` в причине остановки и по элементам.
- `application/delivery.py:193-223` — **confirmed/patch fixed** (blind-hunter): PUT 401/403 останавливает новые записи, но теперь пакет читается для подтверждения возможных частичных изменений до завершения.
- `application/delivery.py:224-230` — **rejected/false** (blind-hunter): точные совпадения уже переходят в `confirmed` даже при ошибке readback следующей попытки; подтверждение не теряется.
- `application/delivery.py:207-214` — **rejected/false** (blind-hunter): до `before_send` приходят только локальные ошибки/истечение deadline, а не HTTP rejection; `skipped` верно отражает отсутствие отправки.
- `adapters/wb.py:35-52` — **rejected/false** (blind-hunter): дробный `Retry-After` — намеренно поддерживаемое расширение секундного значения; покрыто отдельным тестом парсера.
- `adapters/wb.py:399-410` — **rejected/false** (blind-hunter): ограничение большого Retry-After нарушило бы полученную паузу сервера; deadline-aware requests отказываются начинаться до её окончания.
- `application/delivery.py:299-312` — **rejected/false** (blind-hunter): последующий readback проходит через тот же Marketplace limiter; тест с проверкой следующего PUT в `t=7` обнаруживает обход паузы.
- `application/delivery.py:119` — **rejected/false** (blind-hunter): известные ошибки обработки пакета перехватываются локально; неожиданные ошибки намеренно всплывают вместо фиктивного частичного отчёта.
- `tests/test_delivery.py` — **confirmed/patch fixed** (blind-hunter): worker concurrency test заменён с временных sleep на event barrier.
- `tests/test_delivery.py`, `tests/test_wb.py` — **confirmed/patch fixed** (blind-hunter): добавлены проверки HTTP-date retry в delivery, конкурентного Marketplace pacing и 429-паузы для уже ожидающего запроса.
- `adapters/wb.py:376-394` — **confirmed/patch fixed** (edge-case-hunter): попытка и sent-state отмечаются только после pre-send guard и повторной проверки deadline; при истечении времени PUT не отправляется и счётчик не растёт.
- `tests/test_wb.py` — **confirmed/patch fixed** (verification-gap): отдельный конкурентный тест фиксирует start interval нескольких Marketplace calls одного WBApi.
- **Acceptance Auditor:** findings не обнаружены.
- **Follow-up:** Edge Case Hunter и Verification Gap Reviewer не нашли незакрытых проблем. Blind Hunter отметил, что первоначальная конкурентная проверка не доказывала ожидание второго запроса; после добавления event barrier подтвердил, что запрос удерживается в limiter до 429 от первого и стартует на границе cooldown.

### Review Findings

- [x] [Review][Patch] Различать auth-ошибку при проверке склада [`application/delivery.py`]
- [x] [Review][Patch] Читать результат пакета после 401/403 PUT [`application/delivery.py`]
- [x] [Review][Patch] Считать попытку только после финальной проверки deadline [`adapters/wb.py`]
- [x] [Review][Patch] Проверять совместный pacing Marketplace запросов [`tests/test_wb.py`]
- [x] [Review][Patch] Убрать временные задержки из теста worker concurrency [`tests/test_delivery.py`]
- [x] [Review][Patch] Проверить HTTP-date и конкурентный cooldown [`tests/test_delivery.py`, `tests/test_wb.py`]

#### Rejected

- (blind-hunter) Совпавшие данные readback уже подтверждаются в цикле по каждому item; дефект не воспроизводится.
- (blind-hunter) До фактического HTTP ответа `before_send` блокирует только локальные ошибки/deadline; пометка `skipped` верна.
- (blind-hunter) Дробный `Retry-After` явно поддержан и протестирован как допустимое расширение секунд.
- (blind-hunter) Огромный Retry-After нельзя уменьшать без нарушения cooldown, а deadline-aware вызовы отказываются от запроса.
- (blind-hunter) Readback использует тот же Marketplace limiter; существующий тест времени следующего PUT выявляет bypass.
- (blind-hunter) Неожиданное исключение worker намеренно пробрасывается, а не превращается в потенциально неверный итоговый отчёт.

## Design Notes

Публичный сценарий доставки будет пакетным, но подтверждение и состояние остаются по отдельному `chrtId`. Гарантии exactly-once внешнего API нет: перед повтором неопределённой записи используется readback, а повторное присвоение допускается только для ещё не совпавших значений при том же свежем снимке. Для постоянного 4xx не выполняется автоматическое дробление на меньшие пакеты.

## Verification

**Commands:**
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline pytest` — 262 passed; тестовый socket guard блокирует внешние подключения.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline ruff check .` и `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline ruff format --check .` — без ошибок.
- `uv --cache-dir "$env:TEMP/wb-stock-sync-uv-cache" run --locked --offline mypy src` — strict typing без ошибок (15 source files).
