import ipaddress
import math
from datetime import timedelta
import hashlib
from django.core.cache import cache 
from django.core import signing
from django.utils.crypto import constant_time_compare
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from base.models import FailedLoginIP, User


def get_client_ip(request):
  """The real client IP, or None if it can't be read."""
  ip = request.META.get('REMOTE_ADDR', '')

  # Behind Render, the real client IP is added to X-Forwarded-For by the proxy.
  # Read it from the RIGHT: the left part can be faked by the client.
  proxies = settings.LOGIN_TRUSTED_PROXIES
  if proxies > 0:
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    parts = [p.strip() for p in forwarded.split(',') if p.strip()]
    if len(parts) >= proxies:
      ip = parts[-proxies]

  try:
    addr = ipaddress.ip_address(ip)
  except ValueError:
    return None

  # One IPv6 user can own a whole /64 block, so count the block, not the address.
  if addr.version == 6:
    addr = ipaddress.ip_network(f'{addr}/64', strict=False).network_address
  return str(addr)


def seconds_locked(ip):
  """Seconds left on this IP's block, or 0 if it is not blocked."""
  now = timezone.now()
  locked_until = (FailedLoginIP.objects
                  .filter(ip=ip, locked_until__gt=now)
                  .values_list('locked_until', flat=True)
                  .first())
  if locked_until is None:
    return 0
  return math.ceil((locked_until - now).total_seconds())


def record_failure(ip):
  """Add a strike for this IP; block it when it reaches the limit."""
  now = timezone.now()
  window = timedelta(minutes=settings.LOGIN_FAILURE_WINDOW_MINUTES)

  with transaction.atomic():
    row, _ = FailedLoginIP.objects.select_for_update().get_or_create(ip=ip)

    # Start again from zero if the last strike is too old,
    # or if a previous block has already ended.
    too_old = row.last_failure is None or now - row.last_failure > window
    lock_ended = row.locked_until is not None and row.locked_until <= now
    if too_old or lock_ended:
      row.failures = 0
      row.locked_until = None

    row.failures += 1
    row.last_failure = now
    if row.failures >= settings.LOGIN_MAX_FAILED_ATTEMPTS:
      row.locked_until = now + timedelta(minutes=settings.LOGIN_COOLDOWN_MINUTES)
    row.save()

  return row


def reset(ip):
  """Clear an IP's strikes and block (admin unlock)."""
  FailedLoginIP.objects.filter(ip=ip).update(failures=0, locked_until=None)



def record_account_failure(email):
  """Add a strike to this account; flag it when it looks attacked. Never locks it."""
  now = timezone.now()
  window = timedelta(minutes=settings.LOGIN_FAILURE_WINDOW_MINUTES)

  with transaction.atomic():
    user = User.objects.select_for_update().filter(email=email).first()
    if user is None:
      return   # no such account, nothing to track

    # Start again from zero if the last strike is too old.
    if user.last_failed_login is None or now - user.last_failed_login > window:
      user.failed_login_count = 0

    user.failed_login_count += 1
    user.last_failed_login = now
    # Past the limit, every new failure renews the flag while the attack goes on.
    if user.failed_login_count >= settings.LOGIN_ACCOUNT_SUSPICIOUS_FAILURES:
      user.flagged_at = now
    user.save(update_fields=['failed_login_count', 'last_failed_login', 'flagged_at'])


def get_attack_alert():
  """Admin alert: how many accounts were flagged recently, and is that too many?"""
  minutes = settings.LOGIN_ALERT_WINDOW_MINUTES
  since = timezone.now() - timedelta(minutes=minutes)
  count = User.objects.filter(flagged_at__gt=since).count()
  return {
    'active': count >= settings.LOGIN_ALERT_USER_THRESHOLD,
    'flagged_users': count,
    'window_minutes': minutes,
  }

DEVICE_SALT = 'login-trusted-device'

def create_device_token(user):
  data = {'id': user.pk, 'pw': user.get_session_auth_hash()}
  return signing.dumps(data, salt=DEVICE_SALT)

def _device_key(token):
  return 'login-device:' + hashlib.sha256(token.encode()).hexdigest()

def record_device_failure(token):
  """Count a wrong password from a trusted device; too many pause its trust."""
  key = _device_key(token)
  cache.add(key, 0, timeout=settings.LOGIN_COOLDOWN_MINUTES * 60)
  cache.incr(key)

def is_trusted_device(email, token):
  if not token:
    return False
  if cache.get(_device_key(token), 0) >= settings.LOGIN_MAX_FAILED_ATTEMPTS:  
    return False 
  try:
    data = signing.loads(token, salt=DEVICE_SALT,
                         max_age=timedelta(days=settings.LOGIN_DEVICE_TRUST_DAYS))
  except signing.BadSignature:   # faked, damaged or expired
    return False

  user = User.objects.filter(email=email).first()
  return (user is not None and data['id'] == user.pk
          and constant_time_compare(data['pw'], user.get_session_auth_hash()))