from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("quiz", "0051_ai_drafts")]

    operations = [
        migrations.AddField(
            model_name="aidraft",
            name="variant_origin",
            field=models.JSONField(editable=False, null=True),
        ),
    ]
