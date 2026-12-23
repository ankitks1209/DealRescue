"""Public-only Django settings module for the isolated Kipps HTTPS tunnel process.

Serves ONLY the seven Bearer-authenticated ``/api/v1/kipps/*`` POST routes
(``config.urls_kipps_public``) with ``DEBUG = False`` forced. Django Admin,
staff dashboard, and login routes return 404 on this listener; PostgreSQL
remains bound to 127.0.0.1:5433.

``LIVE_MODE_ENABLED`` is inherited unchanged (``False`` by default) from
``config.settings`` and is never togglable from environment variables.
"""
from .settings import *  # noqa: F401,F403

DEBUG = False
ROOT_URLCONF = "config.urls_kipps_public"
