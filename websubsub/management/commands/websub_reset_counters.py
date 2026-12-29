import logging
from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Case, When
from django.urls import resolve, Resolver404

from websubsub.models import Subscription
from websubsub.tasks import subscribe

log = logging.getLogger('websubsub')


class Command(BaseCommand):
    # TODO
    help = 'Reset retry counters for all subscriptions in database.'

    def handle(self, *args, **kwargs):

        Subscription.objects.update(
            connerror_count = 0,
            huberror_count = 0,
            verifytimeout_count = 0,
            verifyerror_count = 0,
            # Keep requests deferred by a hub visible to retry_failed().
            next_retry_time = Case(
                When(unsubscribe_status='requesting', then='next_retry_time'),
                When(unsubscribe_status=None, subscribe_status='requesting', then='next_retry_time')
            ),
            retry_delay = 0,
            retry_queued_at = None,
            subscribe_attempt_time = None,
            unsubscribe_attempt_time = None
        )
        print(
            f'{Subscription.objects.count()} subscriptions retry counters now got'
            ' reset to\n'
            '  connerror_count = 0\n'
            '  huberror_count = 0\n'
            '  verifytimeout_count = 0\n'
            '  verifyerror_count = 0\n'
            '  retry_delay = 0\n'
            '  subscribe_attempt_time = None\n'
            '  unsubscribe_attempt_time = None'
        )
