"""Build the historical library tables used by migration tests."""
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder


def start_at_migration(target):
    """Replace this test database's library tables with the schema at target."""
    app_label = 'django_logic_background'
    models = list(apps.get_app_config(app_label).get_models())
    with connection.schema_editor() as editor:
        for model in reversed(models):
            editor.delete_model(model)
    MigrationRecorder(connection).migration_qs.filter(app=app_label).delete()
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return executor.loader.project_state(target)
