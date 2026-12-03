---
title: 'Story 1.1 — безопасное основание'
type: feature
created: 2026-12-03
status: in-review
route: oneshot
story_id: '1.1'
review_loop_iteration: 0
base_revision: 9e0f7349a245cbe29a280442498d9c8ca7802891
---

<frozen-after-approval reason="объём Story 1.1 утверждён пользователем вместе с планом 03.12.2026">

## Intent

Оператор запускает локальный сервис одной командой uv из закреплённого окружения, получает безопасный статус конфигурации без сети. Реализовать только утверждённую Story 1.1: typed settings с проверкой учебных хостов, склада для сетевого режима, положительных параметров и конкурентности ≤20; каркас CLI; общий очищенный вывод; единственную фабрику HTTP-клиента без реализации синхронизации. По умолчанию dry-run, явные mode/настройки документированы. `.env.example` без секретов; реальные токены не вводятся агентом. Ошибки не раскрывают входные значения. Сетевой режим CLI пока заблокирован как нереализованный, API не вызывается.

Критерии: Given чистое окружение, When запуск uv по lock, Then CLI работает; Given неверная конфигурация с синтетическим токеном, When запуск, Then безопасная ошибка без токена; Given dry-run, When попытка HTTP через фабрику, Then transport запрещает сеть; Given клиент, When redirect/proxy environment, Then нет перехода или proxy-наследования. Проверки pytest/Ruff/mypy и subprocess smoke обязательны. CSV, API mapping, реальная отправка, SQLite, scheduler и UI остаются следующим Stories.

</frozen-after-approval>

## Implementation Notes

- Пробелов намерения и необратимых действий не выявлено. Путь oneshot выбран для одного локального основания без внешних эффектов. Точки изменений: pyproject/uv.lock/.python-version, src/wb_stock_sync/{settings,safety,cli}.py и adapters/http.py; main.py как совместимый entry point, tests и README. Основа dataclass/stdlib, HTTPX; FastAPI/Jinja2 не устанавливаются до UI Story.
- Загрузка настроек — только переданный mapping/os.environ; `.env` не открывается. stdout/stderr идут через очистку; формат ошибок содержит имена полей без значений. Независимый review-layer потребует отдельного решения согласно запрету субагентов.
- Реализация написана; runtime HTTPX 0.29.0, QA pytest 9.2.0/Ruff 0.17.6/mypy 2.4.1, build Hatchling 1.33.0, transitive runtime/QA закреплены uv.lock. API-клиент пока принимает только MockTransport и не добавляет Authorization. Фабрика по умолчанию блокирует даже сетевой режим, а dry-run игнорирует transport и запрещает запрос.
- Авторская целевая проверка закрыла два риска: пропуск Authorization/Cookie в строковом JSON и возможность передать сетевой transport в фабрику. Покрытие очистки расширено на кавычки/знак равенства/составные secret-key. Отдельное независимое ревью ещё не выполнено и не заменяется этим осмотром.
- Автоматически пройдено: 135 pytest tests, Ruff check/format check, strict mypy для 7 исходных файлов. Сначала тестовая socket-защита конфликтовала с Windows asyncio socketpair; исправлена точечным исключением внутри stdlib. Для loopback в sandbox понадобился escalated запуск тестов. Обращений к учебным хостам не было.
- Новый временный venv: offline установка 8 runtime-пакетов из кэша по lock и `wb-stock-sync` дали configuration_ok / network_enabled=false / synchronization_implemented=false, exit 0. Это проверка конфигурации, не синхронизации.
- Story оставлена in-review, не done: установленный workflow требует отдельного blind-hunter контекста. По AGENTS субагенты без отдельного запроса запрещены. Полный review prompt сохранён в review-story-1-1.md; следующий шаг — согласовать способ независимой проверки. Следующая Story не начата.
