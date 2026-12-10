from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0036_book_genres_from_llm"),
    ]

    operations = [
        migrations.AddField(
            model_name="anonymizedreadingprofile",
            name="rating_distribution",
            field=models.JSONField(default=dict),
        ),
    ]
