"""One non-secret preference per batch. Keep the context outside reloaded modules."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from config.env_loader import env_bool


_oauth = ContextVar("batch_oauth_enabled", default=None)


def configured_oauth_enabled() -> bool:
    """WebUI writes the canonical key. Only fall back to the legacy name if unset."""
    return env_bool("PLATFORM_OAUTH_ENABLED", env_bool("REGISTER_PLATFORM_OAUTH_ENABLED", False))


def oauth_enabled() -> bool:
    value = _oauth.get()
    if value is not None:
        return value
    from config import push_to_api
    return bool(push_to_api.PLATFORM_OAUTH_ENABLED)


@contextmanager
def policy_scope(enabled=None):
    token = _oauth.set(oauth_enabled() if enabled is None else enabled)
    try:
        yield
    finally:
        _oauth.reset(token)


def bind_batch_policy(fn):
    """Capture once at submission, not when a worker eventually starts."""
    enabled = oauth_enabled()

    @wraps(fn)
    def scoped(*args, **kwargs):
        with policy_scope(enabled):
            return fn(*args, **kwargs)

    return scoped
