from django.core.exceptions import ImproperlyConfigured

LOCAL_DB_HOSTS = ("127.0.0.1", "localhost", "::1")


def require_local_db_host(host):
    """The M1 database must be a local loopback target. Rejected before any
    connection attempt so settings can never point tests/migrations/seeding
    at an external or live database."""
    if host not in LOCAL_DB_HOSTS:
        raise ImproperlyConfigured(
            "DB_HOST %r is not a local loopback host; refusing to configure." % (host,)
        )
    return host
