import importlib
import pkgutil
from app.scrapers import plugins

for _, module_name, _ in pkgutil.iter_modules(plugins.__path__):
    importlib.import_module(f"app.scrapers.plugins.{module_name}")
