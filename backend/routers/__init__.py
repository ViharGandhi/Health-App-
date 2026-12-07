"""Phase 6 feature endpoints, one router per feature (included by main.py)."""
from routers.energy_bank import router as energy_bank_router
from routers.fitness import router as fitness_router
from routers.forecast import router as forecast_router
from routers.journal import router as journal_router
from routers.push import router as push_router
from routers.reports import router as reports_router
from routers.sleep_planner import router as sleep_planner_router

ROUTERS = (sleep_planner_router, forecast_router, energy_bank_router, fitness_router, reports_router, journal_router,
           push_router)
