import logging
from datetime import timedelta
from urllib.parse import urljoin
from uuid import uuid4

from celery import shared_task
from django.conf import settings
from django.db.models import Q
from django.urls import reverse
from django.utils.timezone import now
from dumblock import lock_or_exit, lock_wait
from requests import post
from requests.exceptions import ConnectionError
from rest_framework import status

from ..models import HubRateLimit, RETRY_INTERVAL, Subscription
from . import subscribe
from . import unsubscribe

logger = logging.getLogger('websubsub.tasks.retry_failed')


@shared_task(name='websubsub.tasks.retry_failed')
def retry_failed():
    """
    This task should be scheduled to launch periodically
    """
    current = now()
    waittime = timedelta(seconds=settings.WEBSUBSUB_VERIFY_WAIT_TIME)
    due = Q(next_retry_time__isnull=True) | Q(next_retry_time__lte=current)
    limited = HubRateLimit.objects.filter(retry_after__gt=current).values('hub_url')
    # An atomic update below claims each retry. Allow a lost task to be queued again.
    ready = Subscription.objects.filter(due).exclude(hub_url__in=limited).exclude(
        retry_queued_at__gt=current - timedelta(seconds=RETRY_INTERVAL)
    )

    #-----------------
    # Subscribe errors
    #-----------------
    verify_timeout = Q(**{
        'subscribe_status': 'verifying',
        # TODO: split this setting for error/timeout counters?
        'verifytimeout_count__lt': settings.WEBSUBSUB_MAX_VERIFY_RETRIES
    }) & (Q(subscribe_attempt_time__isnull=True) | Q(subscribe_attempt_time__lte=current - waittime))
    connerror = Q(**{
        'subscribe_status': 'connerror',
        'connerror_count__lt': settings.WEBSUBSUB_MAX_CONNECT_RETRIES
    })
    huberror = Q(**{
        'subscribe_status': 'huberror',
        'huberror_count__lt': settings.WEBSUBSUB_MAX_HUB_ERROR_RETRIES
    })
    verifyerror = Q(**{
        'subscribe_status': 'verifyerror',
        # TODO: split this setting for error/timeout counters?
        'verifyerror_count__lt': settings.WEBSUBSUB_MAX_VERIFY_RETRIES
    })

    max_reached = Subscription.objects.filter(**{
        'subscribe_status': 'connerror',
        'connerror_count__gte': settings.WEBSUBSUB_MAX_CONNECT_RETRIES,
        'unsubscribe_status__isnull': True
    })
    if max_reached.exists():
        for ssn in max_reached:
            logger.warning(
                f'Subscription {ssn.pk} with topic {ssn.topic} failed to connect '
                f'to the hub at {ssn.hub_url} {settings.WEBSUBSUB_MAX_CONNECT_RETRIES} '
                f'times. Increase settings.WEBSUBSUB_MAX_CONNECT_RETRIES to allow more '
                f'attempts. Or reset retry counters with `./manage.py websub_reset_counters`.'
            )

    errors = verify_timeout | connerror | huberror | verifyerror

    # Exclude explicitly unsubscribed
    deferred = Q(subscribe_status='requesting', next_retry_time__isnull=False)
    tosubscribe = ready.filter((errors | deferred) & Q(unsubscribe_status__isnull=True))

    logger.debug(f'{tosubscribe.count()} subscriptions to retry subscribe.')
    for ssn in tosubscribe:
        if tosubscribe.filter(pk=ssn.pk).update(retry_queued_at=current):
            subscribe.delay(pk=ssn.pk, retry=True)

    #------------------
    # Unubscribe errors
    #------------------
    verify_timeout = Q(**{
        'unsubscribe_status': 'verifying',
        # TODO: split this setting for error/timeout counters?
        'verifytimeout_count__lt': settings.WEBSUBSUB_MAX_VERIFY_RETRIES
    }) & (Q(unsubscribe_attempt_time__isnull=True) | Q(unsubscribe_attempt_time__lte=current - waittime))
    connerror = Q(**{
        'unsubscribe_status': 'connerror',
        'connerror_count__lt': settings.WEBSUBSUB_MAX_CONNECT_RETRIES
    })
    huberror = Q(**{
        'unsubscribe_status': 'huberror',
        'huberror_count__lt': settings.WEBSUBSUB_MAX_HUB_ERROR_RETRIES
    })
    verifyerror = Q(**{
        'unsubscribe_status': 'verifyerror',
        # TODO: split this setting for error/timeout counters?
        'verifyerror_count__lt': settings.WEBSUBSUB_MAX_VERIFY_RETRIES
    })

    errors = verify_timeout | connerror | huberror | verifyerror

    deferred = Q(unsubscribe_status='requesting', next_retry_time__isnull=False)
    tounsubscribe = ready.filter(errors | deferred)
    logger.debug(f'{tounsubscribe.count()} subscriptions to retry unsubscribe.')
    for ssn in tounsubscribe:
        if tounsubscribe.filter(pk=ssn.pk).update(retry_queued_at=current):
            unsubscribe.delay(pk=ssn.pk, retry=True)
