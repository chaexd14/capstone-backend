from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0010_allow_runtime_draft_job_deletion'),
    ]

    operations = [
        migrations.AddField(
            model_name='userrole',
            name='phone',
            field=models.CharField(
                blank=True,
                default='',
                help_text='Default applicant contact phone number',
                max_length=50,
            ),
        ),
    ]
