# Django Logic

Django Logic gives a Django application a business logic layer. Start with the
[PyPI release](https://pypi.org/project/django-logic/) and check the version the application pins.
Search results for 0.4.x describe the retired Celery integration.

Releases from 26.12.17 include version-matched guides in `django_logic/docs/`.
Run this in the application's Python environment to find them.

```sh
python - <<'PYTHON'
from importlib.metadata import version
from importlib.resources import files

print(version('django-logic'), files('django_logic') / 'docs')
PYTHON
```

- Read [the upgrade table](docs/upgrading.md) before changing versions. Databases from 0.4.0 through 0.17.2 need a migration with 3.2.0 first.
- Use `django_logic` in `INSTALLED_APPS`. Bind the process in `AppConfig.ready()`. Pass `user=` when a person acts.
- Background jobs use PostgreSQL and the built-in Linux worker. See [worker commands](docs/workers.md) and [process tests](docs/TESTING_GUIDE.md).

For changes here, read [CONTRIBUTING.md](CONTRIBUTING.md) and [CLAUDE.md](CLAUDE.md).
Run `python tests/manage.py test`. Merge into `staging` and validate there before promoting to `master`.
See [RELEASING.md](RELEASING.md) for release checks.
