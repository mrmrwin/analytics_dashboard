"""Страницы веб-интерфейса (Jinja2). Данные страницы тянут из /api через JS."""

from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter(include_in_schema=False)

PAGES = (
    ("/", "index.html"),
    ("/files", "files.html"),
    ("/report", "report.html"),
    ("/anomalies", "anomalies.html"),
    ("/calibration", "calibration.html"),
    ("/sources", "sources.html"),
    ("/routes", "routes.html"),
)


def _make_page(tpl: str):
    # без return-аннотации: FastAPI пытается вычислять её как response_model
    async def handler(request: Request):
        templates = request.app.state.templates
        # user_id проставляется в ссылки и API-вызовы, если портал его передал
        return templates.TemplateResponse(
            request, tpl,
            {"user_id": request.query_params.get("user_id", ""),
             "active_page": tpl})
    handler.__name__ = f"ui_{tpl.replace('.html', '')}"
    handler.__doc__ = tpl
    return handler


for _path, _tpl in PAGES:
    router.add_api_route(_path, _make_page(_tpl), methods=["GET"])