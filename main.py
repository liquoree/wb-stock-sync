"""Совместимый entry point; основной запуск: uv run --locked wb-stock-sync."""

from wb_stock_sync.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
