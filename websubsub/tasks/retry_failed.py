import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils.timezone import now

from ..models import Subscription
from . import subscribe, unsubscribe
from .retries import retryable

logger = logging.getLogger('websubsub.tasks.retry_failed')


@shared_task(name='websubsub.tasks.retry_failed')
def retry_failed():
    """
    This task should be scheduled to launch periodically
    """
    waittime = timedelta(seconds=settings.WEBSUBSUB_VERIFY_WAIT_TIME)

    deadline = now() - waittime
    limit = settings.WEBSUBSUB_MAX_CONNECT_RETRIES
    if limit is not None:
        max_reached = Subscription.objects.filter(
            subscribe_status='connerror', connerror_count__gte=limit,
            unsubscribe_status__isnull=True,
        )
        for ssn in max_reached:
            logger.warning(
                f'Subscription {ssn.pk} with topic {ssn.topic} failed to connect '
                f'to the hub at {ssn.hub_url} {limit} '
                f'times. Increase settings.WEBSUBSUB_MAX_CONNECT_RETRIES to allow more '
                f'attempts. Or reset retry counters with `./manage.py websub_reset_counters`.'
            )

    # Exclude explicitly unsubscribed topics.
    tosubscribe = Subscription.objects.filter(
        retryable('subscribe', deadline), unsubscribe_status__isnull=True,
    )
    logger.debug(f'{tosubscribe.count()} subscriptions to retry subscribe.')
    for ssn in tosubscribe:
        subscribe.delay(pk=ssn.pk)

    tounsubscribe = Subscription.objects.filter(retryable('unsubscribe', deadline))
    logger.debug(f'{tounsubscribe.count()} subscriptions to retry unsubscribe.')
    for ssn in tounsubscribe:
        unsubscribe.delay(pk=ssn.pk)

