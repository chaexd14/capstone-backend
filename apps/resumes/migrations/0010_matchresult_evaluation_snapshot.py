from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('resumes', '0009_resumework_queued_at')]

    operations = [
        migrations.AddField(
            model_name='matchresult',
            name='evaluation_snapshot',
            field=models.JSONField(blank=True, default=dict, help_text='Evaluation-time score calculation and supporting evidence'),
        ),
    ]
