import ipaddress
import math
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from base.models import FailedLoginIP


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