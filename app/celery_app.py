import os
from celery import Celery
from celery.schedules import crontab

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

celery_app = Celery(
    "land_watcher",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=["app.tasks"],
)

celery_app.conf.timezone = "America/Chicago"
celery_app.conf.beat_schedule = {
    "scrape-wi-surplus-every-30-min": {
        "task": "app.tasks.scrape_source",
        "schedule": 1800.0,
        "args": ("wi_surplus",),
    },
    "scrape-wi-dor-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=0, hour=6),
        "args": ("wi_dor",),
    },
    "scrape-wi-direct-counties-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=10, hour=6),
        "args": ("wi_direct_counties",),
    },
    "scrape-wi-douglas-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=20, hour=6),
        "args": ("wi_douglas_pdf",),
    },
    "scrape-wi-forest-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=25, hour=6),
        "args": ("wi_forest_pdf",),
    },
    "scrape-wi-sawyer-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=30, hour=6),
        "args": ("wi_sawyer_pdf",),
    },
    "enrich-spatial-every-15-min": {
        "task": "app.tasks.enrich_spatial_parcels",
        "schedule": 900.0,
        "args": (100, False),
    },
    "scrape-wi-ashland-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=35, hour=6),
        "args": ("wi_ashland_pdf",),
    },
    "scrape-wi-marinette-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=40, hour=6),
        "args": ("wi_marinette_pdf",),
    },
    "scrape-wi-chippewa-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=45, hour=6),
        "args": ("wi_chippewa_pdf",),
    },
    "scrape-wi-waukesha-pdf-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=50, hour=6),
        "args": ("wi_waukesha_pdf",),
    },
    "scrape-wi-bcpl-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=55, hour=6),
        "args": ("wi_bcpl",),
    },
    "scrape-wi-hansen-re-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=5, hour=7),
        "args": ("wi_hansen_re",),
    },
    "scrape-wi-dot-surplus-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=15, hour=7),
        "args": ("wi_dot_surplus",),
    },
}