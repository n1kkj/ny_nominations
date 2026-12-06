import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("nominations", "0006_participant_partner"),
    ]

    operations = [
        migrations.CreateModel(
            name="DemoVotingLaunch",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.AddField(
            model_name="delivery",
            name="is_demo",
            field=models.BooleanField(default=False, verbose_name="демо"),
        ),
        migrations.AddField(
            model_name="delivery",
            name="selected_nomination",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="nominations.nomination",
            ),
        ),
        migrations.AlterField(
            model_name="delivery",
            name="poll_id",
            field=models.CharField(
                blank=True, max_length=255, null=True, unique=True, verbose_name="ID сообщения",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="delivery",
            name="one_poll_per_voter_ballot",
        ),
        migrations.AddConstraint(
            model_name="delivery",
            constraint=models.UniqueConstraint(
                fields=("ballot", "voter", "is_demo"),
                name="one_poll_per_voter_ballot_mode",
            ),
        ),
    ]
