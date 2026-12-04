---
title: 'Story 3.2 — проверяемая инструкция и пакет сдачи'
type: feature
created: '2026-12-04'
status: done
route: dispatch
story_id: '3.2'
base_revision: d33185ff07910d440bf86a009b284506acb262e8
baseline_commit: d33185ff07910d440bf86a009b284506acb262e8
review_loop_iteration: 0
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
  - '{project-root}/REQUIREMENTS.md'
  - '{project-root}/docs/SUBMISSION.md'
  - '{project-root}/README.md'
---

<frozen-after-approval reason="Согласовано пользователем 2026-12-04">

## Intent

**Problem:** Нет одного проверенного пути для безопасного старта и ZIP сдачи с `.git`; реальный проход и экспорт сессий зависят от пользователя и бота.

**Approach:** Уточнить инструкции, добавить явный read-only `--preflight` и воспроизводимую упаковку чистого репозитория вне проекта. Проверить пробный ZIP и оставить неисполненные действия пользователя в статусе pending.

## Boundaries & Constraints

**Always:** Использовать `uv.lock`; автоматические тесты — только с mock transport. Проектный ZIP включает `.git`, лежит вне проекта и не превышает 20 000 000 байт; исключает `.env`, runtime, кэши, venv и сессии Codex. Проверять рабочее дерево, refs, целостность объектов и секреты в рабочем дереве/доступной истории; значения не выводить. При находке остановиться и сообщить пользователю; историю не переписывать.

**Never:** Агент не нажимает «Проверка», не запускает реальный preflight или write, не вводит токен, не читает и не собирает сессии, не отправляет материалы. `--preflight` запускается только явно, не делает PUT, не создаёт sync run и не переходит к once/periodic. Сессии автоматически не входят в проектный ZIP. Реальный проход остаётся пользовательским.

## I/O & Edge-Case Matrix

| Сценарий | Вход | Результат | Ошибка |
|---|---|---|---|
| Упаковка | чистый Git, внешний путь | ZIP с `.git`, валиден, ≤20 000 000 байт | безопасная ошибка |
| Изменённое дерево | tracked/untracked diff | отказ до создания архива | значения файлов не выводятся |
| Секрет/небезопасный путь | совпадение в файле/истории или output внутри проекта | отказ, историю не менять | сообщить пользователю без значения секрета |
| Финальная сдача не готова | нет файла/прогона/формата вложения | пункты остаются pending | не называть пробный ZIP финальным |

## Confirmed Decisions

- Сессии передаются отдельно: исходными файлами, если принимаются несколько вложений; отдельным `codex-sessions.zip`, если принимаются архивы. Не объединять автоматически. Если бот принимает один неясный формат — приостановить передачу и уточнить у работодателя.
- Добавить `--preflight`: проверить API/token, вывести доступные склады (ID/имя/тип), проверить выбранный склад и barcode mapping. Только разрешённые read-only методы; никакого PUT, once, scheduler или sync run. Агент проверяет только mock transport; реальный preflight после отдельного разрешения выполняет пользователь.
- Проверять секреты в рабочем дереве и доступной истории всех refs; не выводить значения и не переписывать историю. При находке — остановить сборку и сообщить пользователю.

</frozen-after-approval>

## Code Map

- `cli.py`: `--check-csv` локален; штатный once после проверок может отправлять остатки. Новый `--preflight` завершается отдельно.
- `adapters/wb.py`: read-only allowlist — `GET /api/v3/warehouses`, `POST /content/v2/get/cards/list`; preflight никогда не вызывает PUT. Reuse URL validation и safe logger.
- `application/sync.py`, `application/delivery.py`: preflight не вызывает delivery и не пишет sync run.
- README/config/submission docs описывают команды; `tests/conftest.py` блокирует внешнюю сеть. Использовать stdlib ZIP и временные Git fixtures, не читать настоящий `.env` или профиль Codex.

## Tasks & Acceptance

**Execution:**
- [x] `cli.py`, `application/`, `adapters/wb.py` — изолированный `--preflight`; mock-тесты разрешённых методов, результатов, отсутствия PUT/once/scheduler/run.
- [x] `scripts/prepare_submission.py`, `tests/test_submission.py` — внешний ZIP с `.git`; проверки чистого Git, refs/объектов, секретов, исключений, CRC/состава/размера во временных репозиториях.
- [x] README и docs — согласованные dry-run/preflight/real once/упаковка; пользовательские сессии отдельно, неясный single-attachment формат pending.
- [x] Development log и BMAD statuses — фактические проверки и пользовательские pending.

**Acceptance Criteria:**
- Given чистый checkout, when выполняется dry-run, then once сохраняет один результат и завершает процесс без API/scheduler.
- Given явный `--preflight`, when проверяются API/token/склад/mapping, then выводятся результаты read-only allowlist без PUT, once, scheduler или sync run.
- Given чистый Git и внешний путь, when собирается ZIP, then `.git` включён, CRC проходит, размер ≤20 000 000 байт.
- Given diff, секрет, credential или плохой путь, when собирается ZIP, then операция останавливается без значения секрета и без переписывания истории.
- Given пользовательские файл, проход или формат бота не подтверждены, when проверяется сдача, then пункты pending.

## Implementation Notes

- `--preflight` — явная отдельная CLI ветка, использует только список складов и Content cards/list; не создаёт SQLite run и не запускает scheduler/delivery. Сохраняются очищенные HTTP события.
- `scripts/prepare_submission.py` принимает только внешний путь, требует чистый Git и стандартный `.git`, аудитирует рабочие tracked файлы, все refs/reachable objects и конфигурацию remote; отклоняет .env, сессионные пути, чувствительные runtime пути, секретные совпадения, credentials, shallow/external object stores, symlinks и submodules. Временный Git bundle сохраняет все refs и commit IDs, исключая unreachable garbage из копии без изменения исходного `.git`/commit history. ZIP содержит tracked дерево плюс `.git`, имеет фиксированные timestamp/порядок, проходит CRC/readback и ограничен 20 000 000 байт.
- Подготовка сессий намеренно не автоматизирована. Реальный preflight, реальный проход и отправка остаются за пользователем.

## Spec Change Log

## Review Findings

- [x] [Review][Patch] Synchronize the Story status across the spec and sprint/planning files. The mismatch was reproducible in the frontmatter and tracking files; all now report Story 3.2 done.
- [x] [Review][Patch] Explain mapping issues in preflight output. Partial mappings now expose actionable issue details and mark the result partial.
- [x] [Review][Patch] Cover API authorization errors, malformed API schemas, partial mapping/CSV, and CLI exit codes/argument conflicts. Mock-only tests cover these cases.
- [x] [Review][Patch] Stream Git object scanning and fail on `git fsck` errors. The scanner no longer buffers all object output before checking it.
- [x] [Review][Patch] Clarify the `DRY_RUN=true` preflight exception in user documentation; preflight remains explicit and read-only.
- [x] [Review][Patch] Verify the complete ZIP manifest and audit the extracted package. CRC and exact path-set checks pass.
- [x] [Review][Patch] Ensure invalid CSV rows cannot be reported as ready when other rows map. Such results are partial and include issue details.
- [x] [Review][Patch] Protect the audited ZIP payload from changes between scan and archive read. The produced archive is extracted and its actual contents are re-audited before success.
- [x] [Review][Patch] Test blocked and partial preflight CLI exit codes.
- [x] [Review][Patch] Test tracked symlink rejection in the temporary Git packaging fixture.
- [x] Determinism check: two packages from the same clean fixture initially differed due to reflogs and Git index stat cache. Reflogs are omitted from the temporary copy and volatile index fields are normalized while preserving file modes and index extensions; repeated ZIP hashes now match.
- [x] Acceptance Auditor: compared the implementation with the approved specification and acceptance criteria; no findings.

## Review Triage Log

Blind Hunter, Edge Case Hunter, and Verification Gap Reviewer produced 12 actionable findings; each was checked and resolved above. Acceptance Auditor found no deviations from the approved specification. There are no unresolved findings.

## Verification

**Commands:** `python -m pytest -q` — **317 passed**; `ruff check .` — passed; `ruff format --check .` — 54 files already formatted; `mypy src` — no issues in 22 source files. Submission-specific regression tests — **9 passed**, including repeat-build SHA-256 determinism, exact package contents/readback/CRC, reachable refs, omission of unreachable objects, and refusal cases. Tests used mock/fake API only.

**Manual checks:** пользователь отдельно разрешает и выполняет реальный preflight, затем после кнопки «Проверка» — один real once; сам собирает/проверяет оригинальные сессии и отправляет материалы.

**Review:** four independent BMAD review layers completed: 12 actionable findings resolved; Acceptance Auditor reported no findings. No unresolved findings.
