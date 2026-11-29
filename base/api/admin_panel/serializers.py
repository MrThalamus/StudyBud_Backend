from rest_framework.serializers import ModelSerializer, ImageField, CharField, SerializerMethodField, ValidationError, PrimaryKeyRelatedField
from django.db import transaction
from django.contrib.auth import password_validation
from base.models import Room, Topic, Message, User
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
from base.api.serializers import TopicNamesField, RoomTopicsMixin, MAX_TOPICS_PER_ROOM

class AdminUserSerializer(ModelSerializer):
  password = CharField(write_only=True, required=False)

  class Meta:
    model = User
    fields = ['id', 'email', 'username', 'name', 'bio', 'avatar', 'is_active', 'is_staff', 'is_superuser', 'date_joined', 'last_login', 'password']
    read_only_fields = ['date_joined', 'last_login']
    extra_kwargs = {
      'bio': {'allow_blank': True},
    }

  # Case-insensitive uniqueness check (DRF's built-in unique check is case-sensitive,
  # so "Foo@x.com" would slip past it and crash with a 500 on save)
  def validate_email(self, value):
    email = value.lower()
    users = User.objects.filter(email__iexact=email)
    if self.instance:
      users = users.exclude(pk=self.instance.pk)
    if users.exists():
      raise ValidationError('This email already exists')
    return email

  # Same rules as registration / UpdateUserSerializer: lowercase + case-insensitive unique
  def validate_username(self, value):
    username = value.lower()
    users = User.objects.filter(username__iexact=username)
    if self.instance:
      users = users.exclude(pk=self.instance.pk)
    if users.exists():
      raise ValidationError('This username is already taken')
    return username

  def validate_password(self, value):
    password_validation.validate_password(value)
    return value

  def validate(self, data):
    # Password is required when creating a user (optional when editing)
    if self.instance is None and not data.get('password'):
      raise ValidationError({'password': 'This field is required.'})

    # Making a room host an admin would leave their rooms with an admin host
    becoming_admin = data.get('is_superuser') or data.get('is_staff')
    if self.instance and becoming_admin and not self.instance.is_admin:
      hosted = self.instance.room_set.count()
      if hosted:
        room_word = 'room' if hosted == 1 else 'rooms'
        raise ValidationError({'detail': f'This user hosts {hosted} {room_word}. Move them to another host first.'})
    return data


  def create(self, validated_data):
    password = validated_data.pop('password')
    user = User(**validated_data)
    user.set_password(password) #hashes the pass
    user.save()
    return user

  def update(self, instance, validated_data):
    password = validated_data.pop('password', None)
    user = super().update(instance, validated_data)
    if password:
      user.set_password(password)
      user.save()
      for outstanding in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=outstanding)
    return user


class AdminRoomSerializer(RoomTopicsMixin, ModelSerializer):
  host_name = CharField(source='host.username', read_only=True, allow_null=True)
  topic_name = CharField(source='topic.name', read_only=True, allow_null=True)
  topic_names = TopicNamesField()   
  participant_names = SerializerMethodField()
  message_count = SerializerMethodField()

  def get_participant_names(self, obj):
    # Usernames, not str(user): User.__str__ returns the email (USERNAME_FIELD)
    return [user.username for user in obj.participants.all()]

  def get_message_count(self, obj):
    # List/detail come from the annotated queryset; a freshly created room doesn't
    count = getattr(obj, 'message_count', None)
    return count if count is not None else obj.message_set.count()

  class Meta:
    model = Room
    fields = '__all__'   # host, topic, participants are writable for admin
    read_only_fields = ['topic', 'topics']   # topics are set only through topic_names
    extra_kwargs = {
      'host': {'required': True, 'allow_null': False},   # every room needs a host
    }

  # Rooms are hosted by normal users; admins only manage them
  def validate_host(self, user):
    if user.is_admin:
      raise ValidationError("Admins can't host rooms. Choose a normal user.")
    if not user.is_active:
      raise ValidationError('This user is deactivated. Choose an active user.')
    return user
       

class AdminTopicSerializer(ModelSerializer):
  # The rooms that have this topic. Reading: their ids. Writing: the full new list
  # (tick a room = add this topic to it, untick = remove it)
  room_ids = PrimaryKeyRelatedField(source='rooms', many=True, queryset=Room.objects.all(), required=False)
  room_count = SerializerMethodField()
  rooms_left_without_topic = SerializerMethodField()
  host_names = SerializerMethodField()


  class Meta:
    model = Topic
    fields = '__all__'

  def get_room_count(self, obj):
    # List/detail come from the annotated queryset; a freshly created topic doesn't,
    # so fall back to counting (0 for a new topic)
    count = getattr(obj, 'room_count', None)
    return count if count is not None else obj.rooms.count()

  def get_rooms_left_without_topic(self, obj):
    # How many of this topic's rooms have no other topic (they'd show "No topic" if it is deleted).
    # Same fallback idea as room_count: a freshly created topic has no annotation (and no rooms)
    count = getattr(obj, 'rooms_left_without_topic', None)
    if count is not None:
      return count
    return sum(1 for room in obj.rooms.all() if room.topics.count() == 1)

  def get_host_names(self, obj):
    # Unique usernames of everyone hosting a room in this topic (A-Z)
    return sorted({room.host.username for room in obj.rooms.all() if room.host})

  # No duplicate topics (case-insensitive), matching the public API's get-or-create
  def validate_name(self, value):
    name = value.strip()
    topics = Topic.objects.filter(name__iexact=name)
    if self.instance:
      topics = topics.exclude(pk=self.instance.pk)
    if topics.exists():
      raise ValidationError('A topic with this name already exists')
    return name

  # Rules for changing which rooms have this topic
  def validate(self, data):
    if 'rooms' not in data:
      return data   # the request didn't touch the rooms
    wanted = set(data['rooms'])
    current = set(self.instance.rooms.all()) if self.instance else set()

    # Unticked rooms: refuse if this is their only topic (every room needs one)
    stuck = sorted(room.name for room in current - wanted if room.topics.count() == 1)
    if stuck:
      raise ValidationError({'room_ids': [
        f'This is the only topic of: {", ".join(stuck)}. Give them another topic before removing this one.'
      ]})

    # Newly ticked rooms: refuse if they already have the maximum number of topics
    full = sorted(room.name for room in wanted - current if room.topics.count() >= MAX_TOPICS_PER_ROOM)
    if full:
      raise ValidationError({'room_ids': [
        f'Already at the limit of {MAX_TOPICS_PER_ROOM} topics: {", ".join(full)}.'
      ]})
    return data

  def create(self, validated_data):
    rooms = validated_data.pop('rooms', [])
    with transaction.atomic():
      topic = super().create(validated_data)
      self._set_rooms(topic, rooms)
    return topic

  def update(self, topic, validated_data):
    rooms = validated_data.pop('rooms', None)   # None = leave the rooms as they are
    with transaction.atomic():
      topic = super().update(topic, validated_data)
      if rooms is not None:
        self._set_rooms(topic, rooms)
    return topic

  def _set_rooms(self, topic, rooms):
    changed = set(topic.rooms.all()) ^ set(rooms)   # rooms added or removed
    topic.rooms.set(rooms)
    # The old single `topic` column keeps the room's first topic until we remove it in the last step
    for room in changed:
      Room.objects.filter(pk=room.pk).update(topic=room.topics.order_by('id').first())
    # The list query annotated these counts; they're out of date now, so make them recount
    for name in ('room_count', 'rooms_left_without_topic'):
      topic.__dict__.pop(name, None)


class AdminMessageSerializer(ModelSerializer):
  user_avatar = ImageField(source='user.avatar', read_only=True)
  user_name = CharField(source='user.username', read_only=True)
  room_name = CharField(source='room.name', read_only=True)

  class Meta:
    model = Message
    fields = '__all__'
    read_only_fields = ['user', 'room']   # admin can edit the body, not who wrote it or where
