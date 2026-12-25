from django.db import migrations


def add_defaults(apps, schema_editor):
    """Стандартные размеры страниц становятся записями: раньше первая же своя настройка молча заменяла их все."""
    page_sizes = apps.get_model("db_statistics", "DBPaginationSettings")
    if not page_sizes.objects.exists():
        page_sizes.objects.bulk_create([page_sizes(size=size) for size in (10, 20, 50)])


class Migration(migrations.Migration):
    dependencies = [("db_statistics", "0006_health_history")]
    operations = [migrations.RunPython(add_defaults, migrations.RunPython.noop)]
