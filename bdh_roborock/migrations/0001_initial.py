from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="Run",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("robot", models.CharField(max_length=32)),
                ("link", models.CharField(max_length=32)),
                ("begin", models.BigIntegerField()),
                ("end", models.BigIntegerField(default=0)),
                ("duration", models.IntegerField(default=0)),
                ("area", models.BigIntegerField(default=0)),
                ("error", models.IntegerField(default=0)),
                ("complete", models.IntegerField(default=0)),
                ("finish", models.IntegerField(default=-1)),
                ("start_type", models.IntegerField(default=-1)),
                ("map_flag", models.IntegerField(default=-1)),
                ("verdict", models.CharField(max_length=16)),
                ("segs", models.JSONField(null=True)),
                ("stop", models.IntegerField(null=True)),
                ("hid", models.BigIntegerField(null=True)),
                ("drawing", models.JSONField(null=True)),
                ("map", models.CharField(default="none", max_length=8)),
                ("map_tries", models.IntegerField(default=0)),
                ("routine", models.CharField(blank=True, default="", max_length=64)),
            ],
            options={
                "indexes": [models.Index(fields=["robot", "link", "-begin"], name="rr_run_recent")],
                "constraints": [models.UniqueConstraint(fields=("robot", "link", "begin"), name="rr_run_once")],
            },
        ),
        migrations.CreateModel(
            name="Sent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("robot", models.CharField(max_length=32)),
                ("link", models.CharField(max_length=32)),
                ("via", models.CharField(max_length=8)),
                ("ran_at", models.BigIntegerField()),
            ],
        ),
    ]
