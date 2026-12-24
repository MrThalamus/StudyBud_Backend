from django.db import models
from django.utils import timezone
# from django.contrib.auth.models import User
from django.contrib.auth.models import AbstractUser
from django.db.models.deletion import CASCADE

# Create your models here.
class User(AbstractUser):
  name = models.CharField(max_length= 200)
  email = models.EmailField(unique=True)
  bio = models.TextField(null=True)

  avatar= models.ImageField(null=True, default="avatar.svg")

  USERNAME_FIELD = 'email'
  REQUIRED_FIELDS = ['username', 'name']

  
  # One definition of "admin" for the whole app: either flag counts.
  # A property, not a column: no migration needed.
  @property
  def is_admin(self):
    return self.is_superuser or self.is_staff



class Topic(models.Model):
  name = models.CharField(max_length= 200)

  def __str__(self):
    return self.name

class Room(models.Model):
  # Many topics per room (1 to 5, checked in the API). related_name: topic.rooms.all()
  topics = models.ManyToManyField(Topic, related_name='rooms', blank=True)
  host = models.ForeignKey(User, on_delete= models.SET_NULL, null = True)
  name = models.CharField(max_length=200)
  description = models.TextField(null=True, blank=True)
  participants = models.ManyToManyField(User, related_name='participants', blank=True)
  updated = models.DateTimeField(auto_now=True)
  created = models.DateTimeField(auto_now_add = True)

  class Meta:
    ordering = ['-updated', '-created']

  def __str__(self):
    return self.name 

class Message(models.Model):
  user = models.ForeignKey(User, on_delete=models.CASCADE)
  room = models.ForeignKey(Room, on_delete= models.CASCADE)
  body = models.TextField()
  updated = models.DateTimeField(auto_now=True)
  created = models.DateTimeField(auto_now_add = True)

  class Meta:
      ordering = ['-updated', '-created']

  def __str__(self):
    return self.body[0:50]

class FailedLoginIP(models.Model):
  # One row per IP: its strikes and, if blocked, until when.
  ip = models.GenericIPAddressField(unique=True)
  failures = models.PositiveIntegerField(default=0)
  last_failure = models.DateTimeField(null=True, blank=True)
  locked_until = models.DateTimeField(null=True, blank=True)

  class Meta:
    ordering = ['-last_failure']
    verbose_name = 'failed login IP'
    verbose_name_plural = 'failed login IPs'

  @property
  def is_locked(self):
    return self.locked_until is not None and self.locked_until > timezone.now()

  def __str__(self):
    return f'{self.ip} ({self.failures} failures)'