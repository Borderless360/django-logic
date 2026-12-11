"""
Django settings for the full suite.

Requires PostgreSQL (vs SQLite for the local tests).
It is needed for:
  - select_for_update (not supported by SQLite)
  - Proper transaction isolation (SQLite serializes all writes)
  - Worker processes and notifications
"""
import os

from tests.settings import *

TEST_RUNNER = 'tests.runner.FullTestRunner'

DATABASES = {
    'other': DATABASES['other'],
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('POSTGRES_DB', 'django_logic_test'),
        'USER': os.environ.get('POSTGRES_USER', ''),
        'PASSWORD': os.environ.get('POSTGRES_PASSWORD', ''),
        'HOST': os.environ.get('POSTGRES_HOST', 'localhost'),
        'PORT': os.environ.get('POSTGRES_PORT', '5432'),
        'OPTIONS': {
            'connect_timeout': 5,
        },
        'CONN_MAX_AGE': 0,
        'CONN_HEALTH_CHECKS': True,
    }
}

