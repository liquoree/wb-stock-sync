# Настройка локального запуска

Актуально для реализации первого раунда на `main` перед получением второго задания.
Настройки нового задания добавляются сюда после фактической реализации.

## Безопасный запуск и токен

Приложение читает переменные окружения текущего процесса, не загружает `.env`.
Токен хранится в памяти процесса, не выводится в `repr`, не должен попадать в SQLite,
логи, исходники, Git или сессии ИИ. Используется в заголовке `Authorization`.
Для обычного dry-run и monitor токен не нужен. Для явного `--preflight` и реального
once/periodic он нужен даже если preflight вызывается при `DRY_RUN=true`.

Для всех команд из корня проекта требуется uv. Безопасный запуск без API:

```powershell
$env:MODE = 'once'
$env:DRY_RUN = 'true'
$env:STOCKS_FILE_PATH = 'C:\exchange\stocks.csv'
uv run --locked wb-stock-sync --check-csv
uv run --locked wb-stock-sync --mode once
```

Первая команда проверяет только CSV; вторая выполняет локальную симуляцию и
сохраняет историю. Если CSV устарел, текущий код блокирует проход. Не обновляйте
дату исходного файла ради проверки. Бот объявил файлы второго раунда свежими;
реализация ограниченного исключения предстоит после получения нового задания.

## Явная read-only проверка

Выполняется оператором после разрешения, в отдельном PowerShell 5.1, не внутри
сессии Codex. Укажите актуальный путь. Если склад ещё неизвестен, удалите
`WB_WAREHOUSE_ID` из окружения; результат `blocked/configured_warehouse_not_found`
со списком складов при доступном API является ожидаемым. Выберите только
назначенный склад; затем задайте ID и повторите preflight при необходимости.

```powershell
$env:MODE = 'once'
$env:DRY_RUN = 'true'
$env:STOCKS_FILE_PATH = 'C:\exchange\stocks.csv'
Remove-Item Env:WB_WAREHOUSE_ID -ErrorAction SilentlyContinue
$secret = Read-Host 'WB_TOKEN' -AsSecureString
$pointer = [IntPtr]::Zero
try {
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
    $env:WB_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    uv run --locked wb-stock-sync --preflight
    $preflightExit = $LASTEXITCODE
}
finally {
    Remove-Item Env:WB_TOKEN -ErrorAction SilentlyContinue
    if ($pointer -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    $secret.Dispose()
}
Write-Host "PREFLIGHT EXIT CODE: $preflightExit"
```

Для preflight выбранного склада вместо `Remove-Item Env:WB_WAREHOUSE_ID` задайте
`$env:WB_WAREHOUSE_ID = '<проверенный ID>'` с фактическим положительным числом.
`ready` означает наличие однозначных операций, а не отсутствие проблемных строк.
Проверка использует только список складов и чтение каталога, не создаёт sync run,
не вызывает PUT и не продолжает автоматически синхронизацию.

## Разрешённый реальный однократный проход

Только по инструкции работодателя и после осознанного выбора проверенного склада,
точного входного файла и учебного доступа. Пример содержит заполнители, которые
нужно заменить реальными значениями. Не используйте исторический ID автоматически.

```powershell
$env:MODE = 'once'
$env:DRY_RUN = 'false'
$env:WB_WAREHOUSE_ID = '<проверенный ID учебного склада>'
$env:STOCKS_FILE_PATH = 'C:\exchange\stocks.csv'
$secret = Read-Host 'WB_TOKEN' -AsSecureString
$pointer = [IntPtr]::Zero
try {
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
    $env:WB_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    uv run --locked wb-stock-sync --mode once
    $runExit = $LASTEXITCODE
}
finally {
    Remove-Item Env:WB_TOKEN -ErrorAction SilentlyContinue
    $env:DRY_RUN = 'true'
    if ($pointer -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    $secret.Dispose()
}
Write-Host "RUN EXIT CODE: $runExit"
```

Это изменяющая операция. Не повторять её для диагностики без разрешения.
`partial`/exit 2 может означать корректное исключение проблемных строк;
анализируйте sent/confirmed, причины и итоговый статус. При неопределённом исходе
не делать повторный PUT вслепую. Токен наследуют дочерние процессы текущего
PowerShell, поэтому не запускайте из него посторонние инструменты до очистки.
Не задавайте токен в `$PROFILE`, пользовательском/системном окружении, файлах,
аргументах CLI или чате. `finally` очищает переменную и BSTR при нормальном
выходе/обрабатываемом исключении; аварийное завершение процесса не гарантирует
выполнение `finally`.

## Переменные среды

Все настройки читаются из окружения процесса. Числовые настройки — положительные
целые; ограничения дополнительно проверяются `Settings`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `MODE` | `once` | `once`, `periodic`, `monitor`; `--mode` переопределяет |
| `DRY_RUN` | `true` | Offline-симуляция; `false` включает сетевой проход |
| `WB_TOKEN` | пусто | Обязателен для сетевых проходов и явного preflight |
| `WB_WAREHOUSE_ID` | нет | Обязателен для сетевого прохода, опционален для обнаружения склада в preflight |
| `WB_CONTENT_API_BASE_URL` | `https://content-api.essentq.ru` | Учебный Content API |
| `WB_MARKETPLACE_API_BASE_URL` | `https://marketplace-api.essentq.ru` | Учебный Marketplace API |
| `WB_COMMON_API_BASE_URL` | `https://common-api.essentq.ru` | Учебный Common API |
| `STOCKS_FILE_PATH` | `samples/stocks.csv` | Путь к выгрузке |
| `SYNC_INTERVAL_SECONDS` | `60` | Интервал periodic |
| `STALE_FILE_AFTER_SECONDS` | `3600` | Максимальный возраст CSV |
| `MAX_CONCURRENCY` | `20` | Конкурентность, максимум 20 |
| `BATCH_SIZE` | `1000` | Размер пакета, максимум 1000 |
| `MARKETPLACE_INTERVAL_SECONDS` / `CONTENT_INTERVAL_SECONDS` | `1` / `1` | Минимальные интервалы запросов |
| `MAX_ATTEMPTS` | `3` | Максимум попыток, не более 3 |
| `RUN_DEADLINE_SECONDS` | `180` | Deadline этапа delivery, не всего прохода с mapping |
| `CONNECT_TIMEOUT_SECONDS` / `REQUEST_TIMEOUT_SECONDS` / `POOL_TIMEOUT_SECONDS` | `5` / `20` / `5` | Таймауты соединения, запроса и пула |
| `MAPPING_TTL_SECONDS` | `900` | TTL кэша сопоставления |
| `DATA_DIR` | `data` | SQLite-история и lock-файл |
| `LOG_DIR` | `logs` | Очищенный HTTP-журнал |
| `CSV_ENCODING` | `utf-8-sig` | `utf-8` или `utf-8-sig` |
| `LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING, ERROR, CRITICAL |

Разрешены только назначенные учебные URL (допускается завершающий `/`).

## История и монитор

```powershell
uv run --locked wb-stock-sync --history
uv run --locked wb-stock-sync --mode monitor
```

Монитор: `http://127.0.0.1:8000`, только чтение; остановка Ctrl+C.
История не инициирует синхронизацию. Для запуска periodic используйте
`--mode periodic`; по умолчанию он dry-run, если окружение не переопределено.
Для живого periodic нужны отдельное разрешение и все сетевые настройки.
