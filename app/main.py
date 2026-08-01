import asyncio
import contextlib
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
    from app.adaptive.scheduler import start_scheduler as start_adaptive_scheduler
    from app.adaptive.scheduler import stop_scheduler as stop_adaptive_scheduler
    from app.runner import run_forever
    from app.scheduling.scheduler import start_scheduler as start_ops_scheduler
    from app.scheduling.scheduler import stop_scheduler as stop_ops_scheduler

    init_db()
    adaptive_scheduler = start_adaptive_scheduler()
    ops_scheduler = start_ops_scheduler()
    # Fire-and-forget, never awaited inline: TestClient(app) already runs this
    # lifespan on every existing test that instantiates it, and with no
    # persisted access token in the test environment the task just sits in
    # "waiting_for_auth" until cancelled below — it must never block startup.
    runner_task = asyncio.create_task(run_forever())
    try:
        yield
    finally:
        runner_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner_task
        stop_ops_scheduler(ops_scheduler)
        stop_adaptive_scheduler(adaptive_scheduler)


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
