"""
Development settings.
Absolute path: SMS/SMS/settings/dev.py
"""
from .base import *  # noqa: F401,F403
from .base import env, BASE_DIR, supabase_storage_options

DEBUG = True

ALLOWED_HOSTS = sorted(set(env.list("ALLOWED_HOSTS", default=["localhost", "127.0.0.1"]) + [".localhost"]))

DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
    )
}
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

if env.bool("USE_SUPABASE_STORAGE_IN_DEV", default=False):
    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": supabase_storage_options(),
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }

