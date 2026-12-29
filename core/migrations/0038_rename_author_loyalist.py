from django.db import migrations

OLD_NAME = "Author Loyalist"
NEW_NAME = "Author Acolyte"


def _rename_in_dna(dna, old, new):
    """Rename a reader type everywhere it appears in a stored DNA dict. Returns True if anything changed."""
    if not isinstance(dna, dict):
        return False
    changed = False
    if dna.get("reader_type") == old:
        dna["reader_type"] = new
        changed = True
    for item in dna.get("top_reader_types") or []:
        if isinstance(item, dict) and item.get("type") == old:
            item["type"] = new
            changed = True
    scores = dna.get("reader_type_scores")
    if isinstance(scores, dict) and old in scores:
        scores[new] = scores.pop(old)
        changed = True
    return changed


def _rename(apps, old, new):
    for model_name in ("UserProfile", "AnonymizedReadingProfile"):
        apps.get_model("core", model_name).objects.filter(reader_type=old).update(reader_type=new)

    for model_name in ("UserProfile", "AnonymousUserSession"):
        model = apps.get_model("core", model_name)
        rows = model.objects.select_for_update().filter(dna_data__icontains=old).only("pk", "dna_data")
        for row in rows.iterator(chunk_size=200):
            if _rename_in_dna(row.dna_data, old, new):
                model.objects.filter(pk=row.pk).update(dna_data=row.dna_data)


def forwards(apps, schema_editor):
    _rename(apps, OLD_NAME, NEW_NAME)


def backwards(apps, schema_editor):
    _rename(apps, NEW_NAME, OLD_NAME)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0037_anonymizedreadingprofile_rating_distribution"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
