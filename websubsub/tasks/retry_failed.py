import logging
from datetime import timedelta
from urllib.parse import urljoin
from uuid import uuid4

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import Case, F, Q, Value, When
from django.urls import reverse
from django.utils.timezone import now
from dumblock import lock_or_exit, lock_wait
from requests import post
from requests.exceptions import ConnectionError
from rest_framework import status

from ..models import Subscription
from . import subscribe
from . import unsubscribe

logger = logging.getLogger('websubsub.tasks.retry_failed')


@shared_task(name='websubsub.tasks.retry_failed')
def retry_failed():
    """
    This task should be scheduled to launch periodically
    """
    cutoff = now() - timedelta(seconds=settings.WEBSUBSUB_VERIFY_WAIT_TIME)
    timed_out = Subscription.objects.filter(
        Q(**{
            'subscribe_status': 'verifying',
            'subscribe_attempt_time__lt': cutoff,
            'unsubscribe_status__isnull': True
        }) | Q(**{
            'unsubscribe_status': 'verifying',
            'unsubscribe_attempt_time__lt': cutoff
        }),
        verifytimeout_count__lt=settings.WEBSUBSUB_MAX_VERIFY_RETRIES
    )

    # Select before incrementing so the last allowed retry is still sent.
    # Move only the active operation to 'requesting' so the next run won't
    # count the same timeout again while the task is in the queue.
    with transaction.atomic():
        retries = list(timed_out.select_for_update().values_list('pk', 'unsubscribe_status'))
        retry_ids = [pk for pk, _ in retries]
        timed_out.filter(pk__in=retry_ids).update(
            verifytimeout_count=F('verifytimeout_count') + 1,
            subscribe_status=Case(
                When(unsubscribe_status__isnull=True, then=Value('requesting')),
                default=F('subscribe_status')
            ),
            unsubscribe_status=Case(
                When(unsubscribe_status='verifying', then=Value('requesting')),
                default=F('unsubscribe_status')
            )
        )

    for index, (pk, unsubscribe_status) in enumerate(retries):
        try:
            if unsubscribe_status is None:
                subscribe.delay(pk=pk)
            else:
                unsubscribe.delay(pk=pk)
        except Exception:
            # If the broker fails, leave unsent retries for the next run.
            # A worker or a callback may already have changed the status.
            pending = Subscription.objects.filter(verifytimeout_count__gt=0)
            unsent = retries[index:]
            pending.filter(
                pk__in=[pk for pk, status in unsent if status is None],
                subscribe_status='requesting', unsubscribe_status__isnull=True,
                subscribe_attempt_time__lt=cutoff
            ).update(subscribe_status='verifying', verifytimeout_count=F('verifytimeout_count') - 1)
            pending.filter(
                pk__in=[pk for pk, status in unsent if status is not None],
                unsubscribe_status='requesting', unsubscribe_attempt_time__lt=cutoff
            ).update(unsubscribe_status='verifying', verifytimeout_count=F('verifytimeout_count') - 1)
            raise

    # A fast worker may already have recorded a new error for this retry.
    remaining = Subscription.objects.exclude(pk__in=retry_ids)

    #-----------------
    # Subscribe errors
    #-----------------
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
            
    errors = connerror | huberror | verifyerror

    # Exclude explicitly unsubscribed
    tosubscribe = remaining.filter(errors & Q(unsubscribe_status__isnull=True))

    logger.debug(f'{tosubscribe.count()} subscriptions to retry subscribe.')
    for ssn in tosubscribe:
        subscribe.delay(pk=ssn.pk)

    #------------------
    # Unubscribe errors
    #------------------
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

    errors = connerror | huberror | verifyerror
    
    tounsubscribe = remaining.filter(errors)
    logger.debug(f'{tounsubscribe.count()} subscriptions to retry unsubscribe.')
    for ssn in tounsubscribe:
        unsubscribe.delay(pk=ssn.pk)

