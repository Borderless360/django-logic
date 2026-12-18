from django.core.management.base import CommandError
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('django_logic_background', '0001_squashed_0010_proxy_model_label')]

    operations = [
        migrations.AddField('transitionmessage', 'request_key', models.CharField(max_length=255, null=True, blank=True, unique=True)),
        migrations.AddField('transitionmessage', 'request_fingerprint', models.CharField(max_length=64, blank=True, default='', db_default='')),
        migrations.AddField('transitionmessage', 'fairness_key', models.CharField(max_length=255, blank=True, default='', db_default='', db_index=True)),
        migrations.AddField('transitionmessage', 'eligible_at', models.DateTimeField(null=True, blank=True, db_index=True)),
        migrations.AddField('transitionmessage', 'deferral_reason', models.TextField(blank=True, default='', db_default='')),
        migrations.AddField('transitionmessage', 'completion_kind', models.CharField(max_length=16, blank=True, default='', db_default='')),
        migrations.AddField('transitionmessage', 'required_next', models.CharField(max_length=100, blank=True, default='', db_default='')),
    ]

    def apply(self, project_state, schema_editor, collect_sql=False):
        # Django omits the replacement migration when only some of 0001 to 0010 ran.
        if (self.app_label, 'transitionmessage') not in project_state.models:
            raise CommandError(
                'Django Logic cannot find the job model in the migration history. '
                'Follow the steps in django_logic/docs/upgrading.md before continuing. '
                'For versions 0.4.0 to 0.17.2, keep the shared cache and install django-logic==3.2.0. '
                'Run python manage.py migrate with that version first.'
            )
        return super().apply(project_state, schema_editor, collect_sql=collect_sql)
