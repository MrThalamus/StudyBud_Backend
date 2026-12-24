from rest_framework import viewsets, filters, status
from rest_framework.decorators import api_view, permission_classes, action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from django.db.models import Count, Q
from ..serializers import JWTLoginSerializer
from django.db import IntegrityError, transaction
from base.models import Room, Topic, Message, User
from base.api.login_guard import get_attack_alert
from .permissions import IsSuperUser
from .user_import import ImportFileError, parse_upload
from .serializers import (
  AdminUserSerializer, AdminRoomSerializer, AdminTopicSerializer, AdminMessageSerializer
)
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from django.db.models import Case, Count, Q, When

class AdminPagination(PageNumberPagination):
  page_size = 20
  page_size_query_param = 'page_size'
  max_page_size = 100


class AdminBaseViewSet(viewsets.ModelViewSet):
  permission_classes = [IsSuperUser]   # overrides global IsAuthenticatedOrReadOnly
  pagination_class = AdminPagination
  filter_backends = [filters.SearchFilter, filters.OrderingFilter]


#---------------------File import (shared by users and topics)-----------------------------
class ImportMixin:
  """Adds run_import(): file -> rows -> one serializer per row. Partial success: good rows are
  saved, bad rows are reported with their line number."""
  import_required = ('email', 'username', 'name', 'password')   # columns the file must have
  import_optional = ('bio',)                                    # columns it may have

  def prepare_row(self, data):
    """Turn the file's cells into what the serializer expects. Raise ValidationError({field: [msg]})
    to reject the row. The default changes nothing (users and topics need no conversion)."""
    return data

  def run_import(self, request, label_field):
    upload = request.FILES.get('file')
    if upload is None:
      return Response({'detail': 'No file uploaded. Send it in a form field named "file".'},
                      status=status.HTTP_400_BAD_REQUEST)

    # File -> rows. Any whole-file problem (type, size, encoding, header, limits) is a 400
    try:
      rows = parse_upload(upload, required=self.import_required, optional=self.import_optional)
    except ImportFileError as e:
      return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    created, errors = 0, []

    def fail(row, row_errors):
      # label = what the admin recognises the row by (email for users, name for topics)
      errors.append({'row': row.line, 'label': row.data.get(label_field, ''), 'errors': row_errors})

    for row in rows:
      if row.problem:                       # wrong number of values on this line
        fail(row, {'detail': [row.problem]})
        continue

      try:
        data = self.prepare_row(row.data)
      except ValidationError as e:          # e.g. no user has this email
        fail(row, e.detail)
        continue

      serializer = self.get_serializer(data=data)
      if not serializer.is_valid():         # same rules as the "Create" form
        fail(row, serializer.errors)
        continue

      try:
        with transaction.atomic():
          serializer.save()
      except IntegrityError:                # taken by another request at the same moment
        fail(row, {'detail': ['This value was just taken by another request.']})
        continue

      created += 1

    return Response({'created': created, 'failed': len(errors), 'errors': errors},
                    status=status.HTTP_200_OK)


#---------------------Users-----------------------------
class AdminUserViewSet(ImportMixin, AdminBaseViewSet):
  queryset = User.objects.all().order_by('-date_joined')
  serializer_class = AdminUserSerializer
  search_fields = ['email', 'username', 'name']
  ordering_fields = ['id', 'date_joined', 'last_login', 'username']

  def get_queryset(self):
      # Accounts under attack first, then newest first
      since = timezone.now() - timedelta(minutes=settings.LOGIN_ALERT_WINDOW_MINUTES)
      return super().get_queryset().order_by(
        Case(When(flagged_at__gt=since, then=0), default=1),
        '-date_joined',
      )

  def update(self, request, *args, **kwargs):
    response = super().update(request, *args, **kwargs)
    # Changing your OWN password blacklists all your refresh tokens
    # (see AdminUserSerializer.update), so hand back a fresh pair to stay logged in
    if request.data.get('password') and str(kwargs.get('pk')) == str(request.user.pk):
      refresh = JWTLoginSerializer.get_token(request.user)
      response.data['refresh'] = str(refresh)
      response.data['access'] = str(refresh.access_token)
    return response

  def perform_update(self, serializer):
    # Admin can't remove their own admin/staff rights or deactivate themselves
    if serializer.instance == self.request.user:
      data = serializer.validated_data
      if (data.get('is_superuser') is False
          or data.get('is_staff') is False
          or data.get('is_active') is False):
        raise ValidationError({'detail': "You can't remove your own admin access or deactivate yourself."})
    serializer.save()

  def perform_destroy(self, instance):
    if instance == self.request.user:
      raise PermissionDenied("You can't delete your own account.")
    instance.delete()

  @action(detail=False, methods=['post'], url_path='import', parser_classes=[MultiPartParser])
  def import_users(self, request):
    return self.run_import(request, label_field='email')


#---------------------Rooms-----------------------------
class AdminRoomViewSet(ImportMixin, AdminBaseViewSet):
    queryset = (
      Room.objects.select_related('host')
      .prefetch_related('participants', 'topics')
      .annotate(message_count=Count('message', distinct=True))
      .order_by('-updated', '-created')  # annotate() drops the model's default ordering
    )
    serializer_class = AdminRoomSerializer
    search_fields = ['name', 'description', 'topics__name', 'host__username']
    ordering_fields = ['id', 'name', 'created', 'updated', 'message_count']
    import_required = ('name', 'host', 'topics')   # host = the host's email, topics = Python|Django
    import_optional = ('description',)

    def prepare_row(self, data):
      # host: the file has an email, the serializer wants a user id
      host = User.objects.filter(email__iexact=data['host']).first()
      if host is None:
        raise ValidationError({'host': [f'No user with the email "{data["host"]}".']})

      # topics: "Python|Django" -> ["Python", "Django"] (the serializer checks 1 to 5, creates new ones)
      topic_names = [name.strip() for name in data['topics'].split('|') if name.strip()]

      return {**data, 'host': host.pk, 'topic_names': topic_names}

    @action(detail=False, methods=['post'], url_path='import', parser_classes=[MultiPartParser])
    def import_rooms(self, request):
      return self.run_import(request, label_field='name')



#---------------------Topics-----------------------------
class AdminTopicViewSet(ImportMixin, AdminBaseViewSet):
  # Rooms that have exactly one topic: deleting that topic would leave them with none
  _single_topic_rooms = (
    Room.objects.annotate(topic_total=Count('topics')).filter(topic_total=1).values('pk')
  )
  queryset = (
    Topic.objects.annotate(
      room_count=Count('rooms', distinct=True),
      rooms_left_without_topic=Count('rooms', filter=Q(rooms__in=_single_topic_rooms), distinct=True),
    )
    .prefetch_related('rooms__host')  # rooms + their hosts in 2 queries total
    .order_by('name')
  )
  serializer_class = AdminTopicSerializer
  search_fields = ['name']
  ordering_fields = ['id', 'name', 'room_count']
  import_required = ('name',)   # topics file: one column, "name"
  import_optional = ()

  @action(detail=False, methods=['post'], url_path='import', parser_classes=[MultiPartParser])
  def import_topics(self, request):
    return self.run_import(request, label_field='name')


#---------------------Messages-----------------------------
class AdminMessageViewSet(AdminBaseViewSet):
  queryset = Message.objects.select_related('user', 'room').all()
  serializer_class = AdminMessageSerializer
  search_fields = ['body', 'user__username', 'room__name']
  ordering_fields = ['id', 'created', 'updated']
  # No POST: user/room are read-only, so admin can't create messages as someone else
  http_method_names = ['get', 'put', 'patch', 'delete', 'head', 'options']


  # ?room=<id> = only that room's messages (exact match; ?search= is a fuzzy text search)
  def get_queryset(self):
    queryset = super().get_queryset()
    room = self.request.query_params.get('room')
    if room is not None:
      if not room.isdigit():
        raise ValidationError({'room': 'Must be a room id (a number).'})
      queryset = queryset.filter(room_id=room)
    return queryset

#---------------------Dashboard stats------------ 
@api_view(['GET'])
@permission_classes([IsSuperUser])
def adminStats(request):
  return Response({
    'users': User.objects.count(),
    'active_users': User.objects.filter(is_active=True).count(),
    'admins': User.objects.filter(is_superuser=True).count(),
    'rooms': Room.objects.count(),
    'topics': Topic.objects.count(),
    'messages': Message.objects.count(),
    'attack_alert': get_attack_alert(),
  }, status=status.HTTP_200_OK)
