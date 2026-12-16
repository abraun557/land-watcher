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
    "geocode-county-centroids-every-2h": {
        "task": "app.tasks.geocode_county_centroids",
        "schedule": 7200.0,
    },
    "scrape-us-bid4assets-every-2h": {
        "task": "app.tasks.scrape_source",
        "schedule": 7200.0,
        "args": ("us_bid4assets",),
    },
    "scrape-wi-surplus-every-30-min": {
        "task": "app.tasks.scrape_source",
        "schedule": 1800.0,
        "args": ("wi_surplus",),
    },
    "enrich-spatial-every-15-min": {
        "task": "app.tasks.enrich_spatial_parcels",
        "schedule": 900.0,
        "args": (100, False),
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
    "scrape-wi-sawyer-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=30, hour=6),
        "args": ("wi_sawyer_taxdeed",),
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
    "scrape-wi-waukesha-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=50, hour=6),
        "args": ("wi_waukesha_taxdeed",),
    },
    "scrape-wi-bcpl-surplus-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=55, hour=6),
        "args": ("wi_bcpl_surplus",),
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
    "scrape-wi-dane-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=20, hour=7),
        "args": ("wi_dane_taxdeed",),
    },
    "scrape-wi-milwaukee-dcd-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=25, hour=7),
        "args": ("wi_milwaukee_dcd",),
    },
    "scrape-wi-racine-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=30, hour=7),
        "args": ("wi_racine_taxdeed",),
    },
    "scrape-wi-stcroix-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=35, hour=7),
        "args": ("wi_stcroix_taxdeed",),
    },
    "scrape-wi-wood-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=40, hour=7),
        "args": ("wi_wood_taxdeed",),
    },
    "scrape-wi-portage-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=45, hour=7),
        "args": ("wi_portage_taxdeed",),
    },
    "scrape-wi-juneau-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=50, hour=7),
        "args": ("wi_juneau_taxdeed",),
    },
    "scrape-wi-milwaukee-county-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=55, hour=7),
        "args": ("wi_milwaukee_county",),
    },
    "scrape-wi-manitowoc-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=0, hour=8),
        "args": ("wi_manitowoc_taxdeed",),
    },
    "scrape-wi-richland-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=5, hour=8),
        "args": ("wi_richland_taxdeed",),
    },
    "scrape-fl-realtaxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=15, hour=8),
        "args": ("fl_realtaxdeed",),
    },
    "scrape-fl-clerk-taxdeed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=25, hour=8),
        "args": ("fl_clerk_taxdeed",),
    },
    "scrape-me-tax-acquired-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=35, hour=8),
        "args": ("me_tax_acquired",),
    },
    "scrape-ny-tax-foreclosure-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=45, hour=8),
        "args": ("ny_county_taxforeclosure",),
    },
    "scrape-nh-tax-deed-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=55, hour=8),
        "args": ("nh_tax_deed",),
    },
    "scrape-pa-tax-claim-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=5, hour=9),
        "args": ("pa_tax_claim",),
    },
    "scrape-ne-sullivan-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=15, hour=9),
        "args": ("new_england_sullivan",),
    },
    "scrape-ct-tax-sale-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=25, hour=9),
        "args": ("ct_tax_sale",),
    },
    "scrape-mid-atlantic-daily": {
        "task": "app.tasks.scrape_source",
        "schedule": crontab(minute=35, hour=9),
        "args": ("mid_atlantic_tax_sales",),
    },
}
