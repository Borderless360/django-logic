from django.db import migrations, models


def limit_lock_wait(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        # Zero means unlimited. Keep any shorter limit the operator set.
        schema_editor.execute(
            "SELECT set_config('lock_timeout', "
            "LEAST(NULLIF(EXTRACT(EPOCH FROM current_setting('lock_timeout')::interval) * 1000, 0), "
            "5000)::bigint::text, true)"
        )


class Migration(migrations.Migration):
    dependencies = [('django_logic_background', '0024_job_state_result')]

    operations = [
        migrations.RunPython(limit_lock_wait, migrations.RunPython.noop),
        migrations.AddField(
            model_name='transitionmessage', name='failure_pending',
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.AddField(
            model_name='transitionmessage', name='failure_types',
            field=models.JSONField(default=list, blank=True, db_default=[]),
        ),
    ]
