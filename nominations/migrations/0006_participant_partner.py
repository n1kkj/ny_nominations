from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("nominations", "0005_remove_participant_collecting"),
    ]

    operations = [
        migrations.AddField(
            model_name="participant",
            name="partner",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="paired_by",
                to="nominations.participant",
                verbose_name="парочка",
            ),
        ),
    ]
