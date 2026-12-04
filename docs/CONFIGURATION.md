# Настройка локального запуска

## Где хранится токен

Приложение читает `WB_TOKEN` из переменных среды своего процесса. `Settings`
держит значение только в памяти (`repr` скрывает его); HTTP-клиент передаёт
токен в `Authorization`. Приложение не записывает токен в SQLite, логи,
исходники или конфигурационный файл. `.env` автоматически не читается, поэтому
создавать `.env` и `.env.example` не нужно.

Для `DRY_RUN=true` токен не нужен: проход выполняется на локальной имитации и
без обращений к WB. Явная команда `--preflight` — отдельное исключение: она
требует токен даже при `DRY_RUN=true`, потому что выполняет только разрешённые
read-only запросы. CLI внутри этой ветки временно разрешает сетевой transport;
application-функция вызывает только GET списка складов и POST чтения каталога.
Для сетевых команд предпочтительно вводить
секрет скрытым prompt’ом в отдельной PowerShell-сессии. Значение переменной
будет доступно текущему PowerShell и дочерним процессам, запущенным из него;
оно находится в памяти до удаления переменной или закрытия PowerShell. Другие
процессы не наследуют её автоматически. Значение не попадает в историю команды
и не сохраняется в пользовательском или системном окружении Windows.

```powershell
$secret = Read-Host 'WB_TOKEN' -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
try {
    $env:WB_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    $env:MODE = 'once'
    $env:DRY_RUN = 'false'
    $env:WB_WAREHOUSE_ID = '<проверенный ID учебного склада>'
    $env:STOCKS_FILE_PATH = 'C:\exchange\stocks.csv'
    uv run --locked wb-stock-sync
}
finally {
    Remove-Item Env:WB_TOKEN -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    $secret.Dispose()
}
```

Пример выше запускает реальный проход и предназначен только для отдельно
разрешённого запуска. До него проверьте свежий CSV, назначенные учебные URL и
`WB_WAREHOUSE_ID`: обновления могут изменить остатки на учебном Wildberries.
Блок `finally` очищает переменную даже при ошибке или прерывании.

Не задавайте токен в `$PROFILE`, не сохраняйте его в файлах проекта и не
передавайте через аргументы CLI, чат или логи.

## Переменные среды

Все значения ниже читаются из окружения процесса. Если не указано иное,
значение необязательное и имеет показанное значение по умолчанию.

| Переменная | Значение по умолчанию | Назначение |
|---|---|---|
| `MODE` | `once` | `once`, `periodic` или `monitor`; `--mode` переопределяет переменную |
| `DRY_RUN` | `true` | Безопасная симуляция без API-запросов; `false` включает сетевой проход |
| `WB_TOKEN` | пусто | Для сетевых `once`/`periodic` и явного `--preflight`; не нужен для dry-run и monitor |
| `WB_WAREHOUSE_ID` | нет | Выбранный и проверенный склад, обязателен для сетевого прохода |
| `WB_CONTENT_API_BASE_URL` | `https://content-api.essentq.ru` | Назначенный учебный Content API |
| `WB_MARKETPLACE_API_BASE_URL` | `https://marketplace-api.essentq.ru` | Назначенный учебный Marketplace API |
| `WB_COMMON_API_BASE_URL` | `https://common-api.essentq.ru` | Назначенный учебный Common API |
| `STOCKS_FILE_PATH` | `samples/stocks.csv` | Путь к выгрузке остатков |
| `SYNC_INTERVAL_SECONDS` | `60` | Пауза между periodic-проходами |
| `STALE_FILE_AFTER_SECONDS` | `3600` | Максимальный возраст входного CSV |
| `MAX_CONCURRENCY` | `20` | Верхняя граница конкурентности |
| `BATCH_SIZE` | `1000` | Максимальный размер пакета |
| `MARKETPLACE_INTERVAL_SECONDS` / `CONTENT_INTERVAL_SECONDS` | `1` / `1` | Минимальные интервалы запросов |
| `MAX_ATTEMPTS` | `3` | Максимум попыток |
| `RUN_DEADLINE_SECONDS` | `180` | Общий срок прохода |
| `CONNECT_TIMEOUT_SECONDS` / `REQUEST_TIMEOUT_SECONDS` / `POOL_TIMEOUT_SECONDS` | `5` / `20` / `5` | Таймауты соединения, запроса и пула |
| `MAPPING_TTL_SECONDS` | `900` | Время жизни кеша сопоставления |
| `DATA_DIR` | `data` | SQLite-история и lock-файл |
| `LOG_DIR` | `logs` | Очищенный журнал HTTP-событий |
| `CSV_ENCODING` | `utf-8-sig` | Кодировка CSV (`utf-8` или `utf-8-sig`) |
| `LOG_LEVEL` | `INFO` | Уровень журнала |

## Команды

Явная read-only проверка API, склада и сопоставления баркодов:

```powershell
$env:MODE = 'once'
$env:DRY_RUN = 'true'
$env:WB_WAREHOUSE_ID = '<выбранный ID учебного склада>'
uv run --locked wb-stock-sync --preflight
```

Перед запуском установите `WB_TOKEN` через скрытый prompt из раздела выше.
Preflight не выполняется автоматически, не создаёт sync run, не вызывает PUT и
не продолжает работу в `once` или periodic. Автотесты используют mock transport;
реальный запуск выполняет пользователь после отдельного разрешения.

Без токена:

```powershell
$env:MODE = 'once'
$env:DRY_RUN = 'true'
$env:STOCKS_FILE_PATH = 'C:\exchange\stocks.csv'
uv run --locked wb-stock-sync
```

Монитор запускается отдельно командой `uv run --locked wb-stock-sync --mode
monitor` и открывается по `http://127.0.0.1:8000`. Он только читает историю и
не запускает синхронизацию.
