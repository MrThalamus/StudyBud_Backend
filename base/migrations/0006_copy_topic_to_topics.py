from django.db import migrations


def copy_topic_to_topics(apps, schema_editor):
  Room = apps.get_model('base', 'Room')
  for room in Room.objects.exclude(topic=None):
    room.topics.add(room.topic_id)


class Migration(migrations.Migration):

    dependencies = [
        ('base', '0005_room_topics'),
    ]

    operations = [
        migrations.RunPython(copy_topic_to_topics),
    ]