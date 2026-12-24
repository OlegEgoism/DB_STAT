from django.db import migrations

SEPARATOR = "\x1f"


def restore_empty_arguments(apps, schema_editor):
    """Ключ функции — «схема, имя, аргументы». Раньше пустые аргументы терялись, и звезда такой функции не работала."""
    favorites = apps.get_model("db_statistics", "DBFavorite").objects.filter(object_type="function")
    for favorite in favorites:
        if favorite.object_key.count(SEPARATOR) == 1:
            favorite.object_key += SEPARATOR
            favorite.save(update_fields=["object_key"])


class Migration(migrations.Migration):
    dependencies = [("db_statistics", "0002_audit_query_cancel")]

    operations = [migrations.RunPython(restore_empty_arguments, migrations.RunPython.noop)]
