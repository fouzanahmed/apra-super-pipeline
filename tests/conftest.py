"""
Shared pytest configuration.

tests/test_api.py needs the API dependencies from requirements-api.txt (fastapi,
anthropic, httpx). CI installs them, but a plain `pip install -r requirements-local.txt`
environment does not; skip collecting that module there instead of erroring the
whole run, so the ingestion tests can still run.
"""
import importlib.util

collect_ignore = []
if any(importlib.util.find_spec(mod) is None for mod in ("fastapi", "anthropic", "httpx")):
    collect_ignore.append("test_api.py")
