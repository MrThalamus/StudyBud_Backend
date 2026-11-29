from base.models import Topic


def get_or_create_topic(name):
  # Case-insensitive match so "python" reuses an existing "Python" topic
  topic = Topic.objects.filter(name__iexact=name).first()
  if topic is None:
    topic = Topic.objects.create(name=name)
  return topic