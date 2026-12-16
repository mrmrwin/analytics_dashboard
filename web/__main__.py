"""Запуск веб-приложения: python -m web.

Адрес — из окружения: HOST (по умолчанию 0.0.0.0), PORT (по умолчанию 8050).
На сервере обычно запускается systemd-юнитом (см. deploy/ratebot-web.service).
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402

from web.app import create_app  # noqa: E402


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    host = os.environ.get("HOST") or "0.0.0.0"
    port = int(os.environ.get("PORT") or "8050")
    uvicorn.run(create_app(), host=host, port=port)


if __name__ == "__main__":
    main()