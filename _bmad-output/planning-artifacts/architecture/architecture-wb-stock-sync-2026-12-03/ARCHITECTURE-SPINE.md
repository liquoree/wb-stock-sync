---
name: WB Stock Sync
type: architecture-spine
purpose: discussion
altitude: feature
paradigm: layered modular monolith
status: final
created: 2026-12-03
updated: 2026-12-03
approval: approved-2026-12-03
sources: [../../../../REQUIREMENTS.md]
companions: [solution-design.md]
---

# Архитектурный контракт для согласования

## Design Paradigm

Модульный монолит со слоями: domain (CSV и правила) ← application (оркестратор) ← adapters (HTTP, SQLite, файлы, CLI и Web). Domain не импортирует HTTP или Web. Подробности и основания — в memlog и solution-design.md. Архитектура и описанные допущения утверждены пользователем 03.12.2026; реальные запросы API отдельно не разрешены.

## Invariants & Rules

### AD-1 — Граница записи [ADOPTED]

- **Binds:** HTTP adapter, конфигурация, все режимы.
- **Prevents:** запись не в тот контур или изменение чужих сущностей.
- **Rule:** только заданные HTTPS base URLs трёх essentq.ru хостов; allowlist пар метод/путь из solution-design; redirects выключены. Единственный write — PUT остатков выбранного склада. Без явного локального включения записи dry-run не делает сетевых запросов.

### AD-2 — Снимок и валидность

- **Binds:** file adapter, domain, orchestrator.
- **Prevents:** отправка частичной выгрузки, конфликтов и устаревших повторов.
- **Rule:** неизменяемый проверенный снимок; целые неотрицательные количества, баркоды строками. Все конфликты исключаются до отправки. Перед каждым PUT, включая retry, проверяются свежесть и неизменность источника. Пропущенные и отсутствующие в CSV позиции не изменяются.

### AD-3 — Единственный владелец состояния

- **Binds:** CLI, scheduler, Web, repository.
- **Prevents:** пересекающиеся проходы, расхождение отчёта и отправки.
- **Rule:** один процесс/worker, локальный OS-lock на весь процесс синхронизации, asyncio-lock на проход. Orchestrator единолично меняет состояние через repository. Сетевые workers возвращают результаты, не пишут SQLite. Сбой хранения останавливает новые записи WB.

### AD-4 — Однозначная цель

- **Binds:** mapping, batching, CSV.
- **Prevents:** два разных присвоения одному размеру или случайный склад.
- **Rule:** explicit warehouseId проверяется по списку складов; barcode → множество chrtID, допустим ровно один. После mapping сгруппировать по chrtId: одинаковое количество объединить, разное — исключить все связанные строки. Неизвестные и неоднозначные соответствия пропустить с причиной.

### AD-5 — Доставка и подтверждение

- **Binds:** HTTP, retry, orchestrator, UI.
- **Prevents:** перегрузка API и ложный статус успеха.
- **Rule:** семафор до 20 и общий лимитер запросов Marketplace, включая readback/retry. Максимум 1000 операций в пакете. Подтверждение только по чтению соответствующего склада и совпадению chrtId/amount. Пределы попыток и deadline из solution-design. Неподтверждённое не считать успешным.

### AD-6 — Одна модель отчёта

- **Binds:** domain, repository, CLI, UI.
- **Prevents:** двойной подсчёт дублей и утечка секретов между каналами.
- **Rule:** формы состояний, счётчиков и таблиц задаёт solution-design. Время хранится в UTC, UI показывает MSK с обозначением зоны; ID строка UUID, номера строк с заголовком как 1. В UI автоэкранирование; в HTTP-журнале allowlist заголовков и рекурсивное удаление секретов до любого вывода.

## Structural Seed

```mermaid
flowchart LR
  CLI --> O[Application orchestrator]
  Scheduler --> O
  O --> D[Domain CSV validation]
  O --> F[File snapshot adapter]
  O --> W[WB HTTP adapter]
  O --> R[SQLite repository]
  Web[FastAPI read-only UI] --> R
  W --> E[Configured training hosts]
```

Локальная Windows-машина, запуск через uv; сервер только 127.0.0.1. Нет сервисов инфраструктуры. Тестовое окружение использует fake transport, сеть по умолчанию закрыта. Один и тот же orchestrator используется CLI и scheduler; Web только читает историю. Режим once завершает процесс, последующая страница просмотра запускается отдельно без scheduler.

## Stack

| Name | Version |
| --- | --- |
| Python (проверенное окружение) | 3.12.12 |
| FastAPI (кандидат, PyPI) | 0.165.0 |
| HTTPX (кандидат, PyPI) | 0.29.0 |
| Jinja2 (кандидат, PyPI) | 3.1.6 |
| BMAD | 6.12.4 |

SQLite через stdlib; версия движка зависит от Python и фиксируется при сборке окружения. Полный lock зависимостей, Uvicorn, инструменты QA — в первой Story после проверки совместимости. Библиотеки сейчас не установлены.

## Deferred

Watcher, внешний канал уведомлений, многопользовательский доступ и удалённый deployment вне MVP. Детали индексов, CSS и внутренние имена функций решаются в соответствующей Story, сохраняя AD. Учебная совместимость и склад требуют отдельно разрешённого исследования; автоматического переключения контрактов API нет.
