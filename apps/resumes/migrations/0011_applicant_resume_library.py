import django.db.models.deletion
from django.db import migrations, models
import apps.resumes.models


APPLICANT_RESUME_TABLE = 'resumes_applicantresume'


def protect_applicant_resume_table(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return

    quote = schema_editor.quote_name
    relation = f'public.{quote(APPLICANT_RESUME_TABLE)}'
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'talentmatch_runtime'")
        runtime_exists = cursor.fetchone() is not None
        cursor.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
        client_roles = [quote(role) for (role,) in cursor.fetchall()]
        revoke_targets = ', '.join(['PUBLIC', *client_roles])

        cursor.execute(f'ALTER TABLE {relation} ENABLE ROW LEVEL SECURITY')
        cursor.execute(f'ALTER TABLE {relation} FORCE ROW LEVEL SECURITY')
        cursor.execute(f'REVOKE ALL PRIVILEGES ON TABLE {relation} FROM {revoke_targets}')
        cursor.execute('SELECT pg_get_serial_sequence(%s, %s)', [relation, 'id'])
        row = cursor.fetchone()
        sequence = row[0] if row else None
        if sequence:
            cursor.execute(f'REVOKE ALL PRIVILEGES ON SEQUENCE {sequence} FROM {revoke_targets}')
        if runtime_exists:
            cursor.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {relation} TO talentmatch_runtime')
            cursor.execute(f'DROP POLICY IF EXISTS talentmatch_runtime ON {relation}')
            cursor.execute(
                f'CREATE POLICY talentmatch_runtime ON {relation} '
                'TO talentmatch_runtime USING (true) WITH CHECK (true)'
            )
            if sequence:
                cursor.execute(f'GRANT USAGE ON SEQUENCE {sequence} TO talentmatch_runtime')


class Migration(migrations.Migration):

    dependencies = [
        ('resumes', '0010_matchresult_evaluation_snapshot'),
    ]

    operations = [
        migrations.CreateModel(
            name='ApplicantResume',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('user_id', models.UUIDField(db_index=True, help_text='Supabase auth.users UUID')),
                ('label', models.CharField(blank=True, default='', max_length=120)),
                ('is_default', models.BooleanField(default=False)),
                ('file', models.FileField(upload_to=apps.resumes.models.resume_upload_path)),
                ('original_filename', models.CharField(max_length=255)),
                ('file_type', models.CharField(blank=True, default='', max_length=50)),
                ('file_size', models.PositiveIntegerField(default=0)),
                ('file_sha256', models.CharField(db_index=True, max_length=64)),
                ('scan_passed', models.BooleanField(default=False)),
                ('processing_status', models.CharField(
                    choices=[
                        ('PENDING', 'Pending'),
                        ('PROCESSING', 'Processing'),
                        ('COMPLETED', 'Completed'),
                        ('FAILED', 'Failed'),
                        ('PURGED', 'Purged'),
                    ],
                    default='PENDING',
                    max_length=20,
                )),
                ('extracted_text', models.TextField(blank=True, default='')),
                ('extracted_skills', models.JSONField(blank=True, default=list)),
                ('extracted_education', models.JSONField(blank=True, default=list)),
                ('extracted_experience_years', models.FloatField(blank=True, null=True)),
                ('redacted_text', models.TextField(blank=True, default='')),
                ('redacted_data', models.JSONField(blank=True, default=dict)),
                ('uploaded_at', models.DateTimeField(auto_now_add=True)),
                ('processed_at', models.DateTimeField(blank=True, null=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['-is_default', '-uploaded_at', '-id'],
            },
        ),
        migrations.AddConstraint(
            model_name='applicantresume',
            constraint=models.UniqueConstraint(
                fields=('user_id', 'file_sha256'),
                name='unique_applicant_resume_sha256',
            ),
        ),
        migrations.AddConstraint(
            model_name='applicantresume',
            constraint=models.UniqueConstraint(
                condition=models.Q(('is_default', True)),
                fields=('user_id',),
                name='unique_applicant_default_resume',
            ),
        ),
        migrations.AddField(
            model_name='resume',
            name='file_sha256',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='resume',
            name='source_profile_resume',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='application_snapshots',
                to='resumes.applicantresume',
            ),
        ),
        migrations.AlterField(
            model_name='resumework',
            name='kind',
            field=models.CharField(
                choices=[
                    ('evaluate', 'Evaluate'),
                    ('parse_profile', 'Parse Profile'),
                    ('scan', 'Scan'),
                    ('delete', 'Delete'),
                ],
                max_length=16,
            ),
        ),
        migrations.RunPython(protect_applicant_resume_table, migrations.RunPython.noop),
    ]
