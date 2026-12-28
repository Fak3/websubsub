from datetime import timedelta

import responses
from django.test import override_settings
from django.utils.timezone import now
from model_mommy.mommy import make
from websubsub.models import Subscription
from websubsub.tasks import retry_failed

from .base import BaseTestCase


class VerificationTimeoutTests(BaseTestCase):
    """
    A timed-out subscription or cancellation should stop retrying at the verification limit.
    """
    @override_settings(WEBSUBSUB_MAX_VERIFY_RETRIES=1)
    def test_verification_timeout_stops_at_limit(self):
        # GIVEN a subscription and a cancellation that timed out with one retry allowed
        expired = now() - timedelta(seconds=300)
        sub = make(Subscription,
            hub_url='https://hub.example',
            callback_urlname='wscallback',
            subscribe_status='verifying',
            subscribe_attempt_time=expired
        )
        unsub = make(Subscription,
            hub_url='https://hub.example',
            subscribe_status='verifying',
            unsubscribe_status='verifying',
            subscribe_attempt_time=expired,
            unsubscribe_attempt_time=expired
        )

        # AND a hub that accepts both retries without confirming them
        responses.add('POST', 'https://hub.example/', status=202)

        # WHEN the periodic task runs
        retry_failed()

        # THEN both retries are sent and counted
        self.assertEqual(len(responses.calls), 2)
        for ssn in (sub, unsub):
            ssn.refresh_from_db()
            self.assertEqual(ssn.verifytimeout_count, 1)

        # WHEN both retries time out and the periodic task runs again
        expired = now() - timedelta(seconds=300)
        Subscription.objects.filter(pk=sub.pk).update(subscribe_attempt_time=expired)
        Subscription.objects.filter(pk=unsub.pk).update(unsubscribe_attempt_time=expired)
        retry_failed()

        # THEN no further requests are sent
        self.assertEqual(len(responses.calls), 2)
