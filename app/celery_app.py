import os
from celery import Celery
from celery.schedules import crontab

redis_url = os.getenv("REDIS_URL", "redis://redis:6379/0")

celery_app = Celery("land_watcher", broker=redis_url, backend=redis_url)
celery_app.conf.timezone = "America/Chicago"
celery_app.conf.beat_schedule = {
    "scrape-wi-surplus-hourly": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=0),
        "args": ("wi_surplus",),
    },
}
celery_app.autodiscover_tasks(["app"])
import os
from celery import Celery

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

celery_app = Celery(
    "land_watcher",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=["app.tasks"],
)

celery_app.conf.beat_schedule = {
    "scrape-wi-surplus-every-30-min": {
        "task": "app.tasks.scrape_source",
        "schedule": 1800.0,
        "args": ("wi_surplus",),
    },
}
celery_app.conf.timezone = "America/Chicago"