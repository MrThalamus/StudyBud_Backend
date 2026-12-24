from rest_framework.serializers import ModelSerializer, CharField, ValidationError, ImageField, IntegerField, ListField
from base.models import Room, Topic, Message, User
from django.contrib.auth.password_validation import validate_password
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from django.db import transaction
from base.api.topic_helpers import get_or_create_topic
from rest_framework.exceptions import AuthenticationFailed, Throttled
from base.api.login_guard import (
  get_client_ip, seconds_locked, record_failure, record_account_failure,
  create_device_token, is_trusted_device, record_device_failure,
)

TOPIC_NAME_MAX_LENGTH = Topic._meta.get_field('name').max_length
MAX_TOPICS_PER_ROOM = 5


class TopicNamesField(ListField):
  child = CharField(max_length=TOPIC_NAME_MAX_LENGTH)   # every item: text, trimmed, not blank
  default_error_messages = {
    'min_length': 'Add at least one topic.',
    'max_length': f'A room can have at most {MAX_TOPICS_PER_ROOM} topics.',
  }

  def __init__(self, **kwargs):
    kwargs.setdefault('min_length', 1)
    kwargs.setdefault('max_length', MAX_TOPICS_PER_ROOM)
    super().__init__(**kwargs)

  # Writing: the names must be unique, ignoring upper/lower case
  def to_internal_value(self, data):
    names = super().to_internal_value(data)   # list, items trimmed, none blank
    seen = set()
    for name in names:
      key = name.lower()
      if key in seen:
        raise ValidationError(f'"{name}" is listed more than once.')
      seen.add(key)
    return names

  # Reading: take the room's topics and show their names, sorted
  def get_attribute(self, room):
    return room.topics

  def to_representation(self, topics):
    return sorted(topic.name for topic in topics.all())

class RoomTopicsMixin:
  """Saves a room's `topic_names`. Put it BEFORE ModelSerializer in the class bases."""

  def create(self, validated_data):
    names = validated_data.pop('topic_names')
    with transaction.atomic():
      topics = [get_or_create_topic(name) for name in names]
      room = super().create(validated_data)
      room.topics.set(topics)
    return room

  def update(self, room, validated_data):
    names = validated_data.pop('topic_names', None)   # None = the request didn't touch topics
    with transaction.atomic():
      if names is not None:
        topics = [get_or_create_topic(name) for name in names]
      room = super().update(room, validated_data)
      if names is not None:
        room.topics.set(topics)                        # replaces the old list
    return room

class RoomSerializer(RoomTopicsMixin, ModelSerializer):
  host_name = CharField(source='host.username', read_only=True, allow_null=True)
  host_avatar = ImageField(source='host.avatar', read_only=True, allow_null=True)
  topic_names = TopicNamesField()      # was required=False, now required on create

  class Meta:
    model = Room
    fields = '__all__'
    read_only_fields = ['host', 'participants', 'topics']

class TopicSerializer(ModelSerializer):
  room_count = IntegerField(read_only=True)

  class Meta:
    model = Topic 
    fields = '__all__'

class MessageSerializer(ModelSerializer):
  user_name = CharField(source='user.username', read_only=True)
  user_avatar = ImageField(source='user.avatar', read_only=True)
  room_name = CharField(source='room.name', read_only=True)

  class Meta:
    model = Message  
    fields = '__all__'
    read_only_fields = ['user', 'room']

class RegisterSerializer(ModelSerializer):
  password1 = CharField(write_only=True)
  password2 = CharField(write_only=True)
  
  class Meta:
    model = User
    fields = ['id', 'name', 'username', 'email', 'password1', 'password2']

  def validate_email(self, value):
    getGmail = value.lower()
    if User.objects.filter(email__iexact=getGmail).exists():
      raise ValidationError('This email already exists')
    return getGmail
    
  def validate_username(self, value):
    username = value.lower()
    if User.objects.filter(username__iexact=username).exists():
      raise ValidationError('This username is already taken')
    return username


  def validate(self, data):
    if data['password1'] != data['password2']:
      raise ValidationError({'password2': 'Passwords do not match'})
    validate_password(data['password1'])
    return data
  
  def create(self, validated_data):
    password = validated_data.pop('password1')
    validated_data.pop('password2')
    return User.objects.create_user(password=password, **validated_data)

class UserSerializer(ModelSerializer):
  class Meta:
    model = User
    fields = ['id', 'name', 'username', 'bio', 'avatar']

class UpdateUserSerializer(ModelSerializer):
  class Meta:
    model = User
    fields = ['id', 'avatar', 'name', 'username', 'email', 'bio', 'is_superuser']
    read_only_fields = ['is_superuser']
    extra_kwargs = {
      'bio': {'allow_blank': True},
    }


  def validate_email(self, value):
    email = value.lower()
    if User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
      raise ValidationError('This email already exists')
    return email

  def validate_username(self, value):
    username = value.lower()
    if User.objects.filter(username__iexact=username).exclude(pk=self.instance.pk).exists():
      raise ValidationError('This username is already taken')
    return username


class JWTLoginSerializer(TokenObtainPairSerializer):
  # Sent by a browser that logged in before; optional.
  device_token = CharField(required=False, allow_blank=True, allow_null=True, write_only=True)

  @classmethod
  def get_token(cls, user):
    token = super().get_token(user)
    token['username'] = user.username
    token['is_superuser'] = user.is_superuser
    return token
  
  def validate(self, attrs):
    attrs['email'] = attrs['email'].lower()
    device_token = attrs.pop('device_token', None)
    trusted = is_trusted_device(attrs['email'], device_token)

    # 1. Blocked IP: refuse before checking the password, unless the device is trusted.
    ip = get_client_ip(self.context['request'])
    if ip and not trusted:
      wait = seconds_locked(ip)
      if wait:
        minutes = -(-wait // 60)   # round up to whole minutes
        unit = 'minute' if minutes == 1 else 'minutes'
        raise Throttled(detail=f'Too many failed login attempts. Try again in {minutes} {unit}.')

    # 2. Check email + password. Wrong → add a strike to the device or the IP.
    try:
      data = super().validate(attrs)
    except AuthenticationFailed:
      if trusted:
        record_device_failure(device_token)
      elif ip:
        record_failure(ip)
      record_account_failure(attrs['email'])
      raise

    # 3. Correct → tokens, user, and a fresh device token.
    data['user'] = UpdateUserSerializer(self.user).data
    data['device_token'] = create_device_token(self.user)
    return data

    
    
