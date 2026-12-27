from datetime import timedelta
from unittest.mock import call, patch

from django.test import TestCase, override_settings
from django.utils.timezone import now

from websubsub.models import Subscription
from websubsub.tasks import retry_failed, subscribe, unsubscribe
from websubsub.tasks.retries import retries_left


class RetryLimitTests(TestCase):
    def test_remaining_attempts(self):
        self.assertEqual(retries_left(None, 100), 'unlimited')
        self.assertEqual(retries_left(2, 1), 1)
        self.assertEqual(retries_left(2, 5), 0)

    def create(self, topic, status, count, unsub=False, age=300):
        attempt = now() - timedelta(seconds=age)
        return Subscription.objects.create(
            topic=topic, hub_url='https://hub.example', callback_urlname='callback',
            subscribe_status=status, unsubscribe_status=status if unsub else None,
            subscribe_attempt_time=attempt, unsubscribe_attempt_time=attempt,
            connerror_count=count, huberror_count=count,
            verifyerror_count=count, verifytimeout_count=count,
        )

    @override_settings(WEBSUBSUB_MAX_CONNECT_RETRIES=None,
                       WEBSUBSUB_MAX_HUB_ERROR_RETRIES=None,
                       WEBSUBSUB_MAX_VERIFY_RETRIES=None)
    def test_unlimited_retries_respect_status_and_timeout(self):
        statuses = ['connerror', 'huberror', 'verifyerror', 'verifying']
        subscriptions = [self.create(s, s, 100) for s in statuses]
        cancellations = [self.create('cancel-' + s, s, 100, unsub=True) for s in statuses]
        self.create('recent', 'verifying', 100, age=1)
        self.create('done', 'verified', 100)
        with patch.object(subscribe, 'delay') as sub, patch.object(unsubscribe, 'delay') as unsub:
            retry_failed()
            self.assertCountEqual(sub.call_args_list, [call(pk=s.pk) for s in subscriptions])
            self.assertCountEqual(unsub.call_args_list, [call(pk=s.pk) for s in cancellations])

    @override_settings(WEBSUBSUB_MAX_CONNECT_RETRIES=2,
                       WEBSUBSUB_MAX_HUB_ERROR_RETRIES=0,
                       WEBSUBSUB_MAX_VERIFY_RETRIES=None)
    def test_independent_limits(self):
        allowed = self.create('below', 'connerror', 1)
        self.create('at-limit', 'connerror', 2)
        self.create('disabled', 'huberror', 0)
        unlimited = self.create('unlimited', 'verifyerror', 100, unsub=True)
        with patch.object(subscribe, 'delay') as sub, patch.object(unsubscribe, 'delay') as unsub:
            retry_failed()
            sub.assert_called_once_with(pk=allowed.pk)
            unsub.assert_called_once_with(pk=unlimited.pk)
