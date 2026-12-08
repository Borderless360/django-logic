import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('django_logic_background', '0023_remove_state_lock_ownership')]

    operations = [
        migrations.CreateModel(
            name='JobStateResult',
            fields=[
                ('job', models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True, related_name='+',
                    serialize=False, to='django_logic_background.transitionmessage',
                )),
                ('value', models.TextField()),
            ],
        ),
        # Keep the job decisions if someone asks Django to unapply this migration.
        migrations.RunPython(migrations.RunPython.noop),
    ]
