from datetime import timedelta
from unittest.mock import call, patch

import responses
from django.test import override_settings
from django.utils.timezone import now
from requests.exceptions import ConnectionError

from websubsub.models import Subscription
from websubsub.tasks import retry_failed, subscribe, unsubscribe

from .base import BaseTestCase


class RetryLimitTests(BaseTestCase):
    def create(self, topic, status, count, unsub=False, age=300):
        attempt = now() - timedelta(seconds=age)
        return Subscription.objects.create(
            topic=topic, hub_url='https://hub.example', callback_urlname='wscallback',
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

    @override_settings(WEBSUBSUB_MAX_VERIFY_RETRIES=1)
    def test_verification_timeout_stops_at_limit(self):
        sub = self.create('subscribe', 'verifying', 0)
        unsub = self.create('unsubscribe', 'verifying', 0, unsub=True)
        responses.add('POST', 'https://hub.example/', status=202)
        retry_failed()
        self.assertEqual(len(responses.calls), 2)
        for ssn in (sub, unsub):
            ssn.refresh_from_db()
            self.assertEqual(ssn.verifytimeout_count, 1)

        expired = now() - timedelta(seconds=300)
        Subscription.objects.filter(pk=sub.pk).update(subscribe_attempt_time=expired)
        Subscription.objects.filter(pk=unsub.pk).update(unsubscribe_attempt_time=expired)
        retry_failed()
        self.assertEqual(len(responses.calls), 2)

    @override_settings(WEBSUBSUB_MAX_CONNECT_RETRIES=None,
                       WEBSUBSUB_MAX_HUB_ERROR_RETRIES=None)
    def test_unlimited_retries_in_error_logs(self):
        sub = self.create('subscribe', 'connerror', 100)
        unsub = self.create('unsubscribe', 'connerror', 100, unsub=True)
        for task, ssn in ((subscribe, sub), (unsubscribe, unsub)):
            responses.add('POST', 'https://hub.example/', body=ConnectionError('offline'))
            responses.add('POST', 'https://hub.example/', status=503)
            with self.assertLogs('websubsub.tasks', level='ERROR') as logs:
                task(pk=ssn.pk)
                task(pk=ssn.pk)
            self.assertEqual(sum('Retries left: unlimited' in line for line in logs.output), 2)
            ssn.refresh_from_db()
            self.assertEqual(ssn.connerror_count, 101)
            self.assertEqual(ssn.huberror_count, 101)
