# Contributing to Django Logic

Use [Discussions](https://github.com/Borderless360/django-logic/discussions) for questions about your application.
[Open an issue](https://github.com/Borderless360/django-logic/issues/new/choose) for a bug or before you start a major change.
Read the [code of conduct](CODE_OF_CONDUCT.md). Report [security concerns privately](SECURITY.md).

## Run the tests

Start in the repository root with Python 3.11 or later.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python tests/manage.py test
```

The default suite uses SQLite. To run just the transition tests, use `python tests/manage.py test tests.test_transition`.

For worker, database or concurrency changes, run the full suite on Linux with a dedicated PostgreSQL test service.
The database user needs permission to create test databases.
Set `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` for that service.
The [stability workflow](.github/workflows/stability.yml) gives a working example.

```sh
DJANGO_SETTINGS_MODULE=tests.settings_stability python tests/manage.py test
```

## Submit a change

1. Start a branch from the latest `staging`. Open your pull request against `staging`, including for documentation changes.
2. Describe the behavior you want to change. For a bug, add a test that fails before the fix.
3. Update the relevant guides and examples. Use [the testing guide](docs/TESTING_GUIDE.md) for examples of process tests.
4. List the checks you ran and anything you could not test. Remove private data from examples and logs.

Maintainers verify the change on `staging` before they promote it to `master`.
Keep unrelated staged work out of a focused promotion. See [Releasing Django Logic](RELEASING.md) for release checks.
