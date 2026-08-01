from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import InstrumentMode, TradingMode
from app.dashboard.api import router as dashboard_router
from app.persistence.db import get_runtime_config, get_session, init_db
from app.strategy.registry import AVAILABLE_STRATEGIES


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app.adaptive.scheduler import start_scheduler, stop_scheduler

    init_db()
    scheduler = start_scheduler()
    try:
        yield
    finally:
        stop_scheduler(scheduler)


app = FastAPI(title="kite-algo-bot", lifespan=lifespan)
app.include_router(dashboard_router)

templates = Jinja2Templates(directory=str(Path(__file__).parent / "dashboard" / "templates"))


@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request) -> HTMLResponse:
    with get_session() as session:
        config = get_runtime_config(session)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "config": config,
                "available_strategies": list(AVAILABLE_STRATEGIES.keys()),
                "instrument_modes": [m.value for m in InstrumentMode],
                "trading_modes": [m.value for m in TradingMode],
            },
        )
