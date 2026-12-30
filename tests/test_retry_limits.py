from datetime import datetime, timedelta
from unittest.mock import patch

import responses
from django.core.management import call_command
from django.test import override_settings
from django.utils.timezone import now
from model_mommy.mommy import make
from requests.exceptions import ConnectionError

from websubsub.models import Subscription
from websubsub.tasks import retry_failed, subscribe, unsubscribe

from .base import BaseTestCase


class RetryLimitTests(BaseTestCase):
    """
    Each subscription backs off independently after a failure. Retries respect
    the configured limit for each failure type.
    """
    def setUp(self):
        # GIVEN a fixed clock so the periodic task can run exactly when a retry is due
        self.clock = patch('django.utils.timezone.datetime').start()
        self.clock.utcnow.return_value = datetime(2020, 1, 1)

    @override_settings(WEBSUBSUB_MAX_CONNECT_RETRIES=3)
    def test_connection_errors(self):
        # GIVEN a subscription and a cancellation that cannot reach the hub
        sub = make(Subscription, hub_url='http://hub.io', callback_urlname='wscallback')
        unsub = make(Subscription, hub_url='http://hub.io', unsubscribe_status='requesting')
        responses.add('POST', 'http://hub.io', body=ConnectionError('offline'))
        subscribe(pk=sub.pk)
        unsubscribe(pk=unsub.pk)

        # WHEN the periodic task runs just before the first retry
        self.clock.utcnow.return_value += timedelta(seconds=599)
        retry_failed()

        # THEN neither request is repeated
        self.assertEqual(len(responses.calls), 2)

        # WHEN both retries are due and fail again
        self.clock.utcnow.return_value += timedelta(seconds=1)
        retry_failed()

        # THEN both requests are sent once more
        self.assertEqual(len(responses.calls), 4)

        # AND the next wait doubles to twenty minutes
        for ssn in (sub, unsub):
            ssn.refresh_from_db()
            self.assertEqual(ssn.connerror_count, 2)
            self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=20))

    @override_settings(WEBSUBSUB_MAX_CONNECT_RETRIES=2,
                       WEBSUBSUB_MAX_HUB_ERROR_RETRIES=0,
                       WEBSUBSUB_MAX_VERIFY_RETRIES=1)
    def test_independent_limits(self):
        # GIVEN failures without a retry date, including one below its limit
        allowed = make(Subscription, subscribe_status='connerror', connerror_count=1)
        make(Subscription, subscribe_status='connerror', connerror_count=2)
        make(Subscription, subscribe_status='huberror', huberror_count=0)
        make(Subscription, unsubscribe_status='verifyerror', verifyerror_count=1)

        # AND a recent verification and an expired cancellation
        make(Subscription, subscribe_status='verifying', subscribe_attempt_time=now())
        expired = make(Subscription,
            subscribe_status='connerror',
            unsubscribe_status='verifying',
            unsubscribe_attempt_time=now() - timedelta(minutes=5)
        )

        # WHEN the periodic task checks which requests are due
        with patch.object(subscribe, 'delay') as sub, patch.object(unsubscribe, 'delay') as unsub:
            retry_failed()

            # THEN only the connection failure below its limit is queued
            sub.assert_called_once_with(pk=allowed.pk, retry=True)

            # AND the expired cancellation is queued separately
            unsub.assert_called_once_with(pk=expired.pk, retry=True)

    def test_hub_errors(self):
        # GIVEN two requests to the same hub with different failure histories
        sub = make(Subscription, hub_url='http://hub.io', callback_urlname='wscallback',
                   subscribe_status='huberror', subscribe_attempt_time=now() - timedelta(seconds=76800),
                   next_retry_time=now())
        unsub = make(Subscription, hub_url='http://hub.io', unsubscribe_status='requesting')
        responses.add('POST', 'http://hub.io', status=500)

        # WHEN the hub rejects both requests
        subscribe(pk=sub.pk)
        unsubscribe(pk=unsub.pk)

        # THEN the repeated failure reaches the one-day cap
        sub.refresh_from_db()
        self.assertEqual(sub.next_retry_time, now() + timedelta(days=1))

        # AND the cancellation starts with its own ten-minute wait
        unsub.refresh_from_db()
        self.assertEqual(unsub.next_retry_time, now() + timedelta(minutes=10))

    def test_late_cancellation_retry(self):
        # GIVEN a cancellation whose twenty-minute wait ended five minutes ago
        ssn = make(Subscription, hub_url='http://hub.io', unsubscribe_status='huberror',
                   subscribe_attempt_time=now() - timedelta(days=2),
                   unsubscribe_attempt_time=now() - timedelta(minutes=25),
                   next_retry_time=now() - timedelta(minutes=5))
        responses.add('POST', ssn.hub_url, status=503)

        # WHEN the periodic task retries it late and the request fails
        retry_failed()

        # THEN only the previous cancellation delay doubles
        ssn.refresh_from_db()
        self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=40))

    def test_static_subscription_waiting_to_retry(self):
        # GIVEN a failed static subscription waiting for its next retry
        ssn = make(Subscription, topic='news', hub_url='http://hub.io/',
                   callback_urlname='wscallback', static=True, subscribe_status='huberror',
                   subscribe_attempt_time=now(), next_retry_time=now() + timedelta(minutes=10))
        responses.add('POST', ssn.hub_url, status=503)

        # WHEN the static subscriptions are loaded again
        with self.settings(WEBSUBSUB_HUBS={ssn.hub_url: {
            'subscriptions': [{'topic': ssn.topic, 'callback_urlname': ssn.callback_urlname}]
        }}):
            call_command('websub_static_subscribe')

            # THEN no request is sent before the retry is due
            self.assertEqual(len(responses.calls), 0)

            # WHEN the command runs again at the deadline and the hub still fails
            self.clock.utcnow.return_value += timedelta(minutes=10)
            call_command('websub_static_subscribe')

        # THEN the previous delay doubles
        ssn.refresh_from_db()
        self.assertEqual(len(responses.calls), 1)
        self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=20))

    def test_verification_timeout(self):
        # GIVEN a hub that accepts requests without sending a verification
        ssn = make(Subscription, hub_url='http://hub.io', callback_urlname='wscallback')
        responses.add('POST', 'http://hub.io', status=202)
        subscribe(pk=ssn.pk)

        # WHEN the initial verification wait expires
        self.clock.utcnow.return_value += timedelta(seconds=61)
        retry_failed()

        # THEN another request is made
        self.assertEqual(len(responses.calls), 2)

        # WHEN the same wait elapses again
        self.clock.utcnow.return_value += timedelta(seconds=61)
        retry_failed()

        # THEN the timeout retry must still wait for its longer delay
        self.assertEqual(len(responses.calls), 2)

    def test_delayed_verification_error(self):
        # GIVEN the hub accepts a retry after a ten-minute delay
        ssn = make(Subscription, hub_url='http://hub.io', callback_urlname='wscallback',
                   subscribe_status='huberror', subscribe_attempt_time=now() - timedelta(minutes=10),
                   next_retry_time=now())
        responses.add('POST', ssn.hub_url, status=202)
        retry_failed()

        # WHEN the hub takes 45 seconds to send a malformed challenge
        self.clock.utcnow.return_value += timedelta(seconds=45)
        self.client.get(ssn.reverse_fullurl(), {'hub.topic': ssn.topic, 'hub.mode': 'subscribe'})

        # THEN the subscription waits twenty minutes from the verification error
        ssn.refresh_from_db()
        self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=20))

        # WHEN the next request fails too
        self.clock.utcnow.return_value += timedelta(minutes=20)
        responses.replace('POST', ssn.hub_url, status=503)
        retry_failed()

        # THEN the wait doubles without including the time spent waiting for the callback
        ssn.refresh_from_db()
        self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=40))

    def test_verification_resets_backoff(self):
        # GIVEN a subscription awaiting verification
        ssn = make(Subscription, callback_urlname='wscallback', subscribe_status='verifying')
        data = {'hub.topic': ssn.topic, 'hub.mode': 'subscribe', 'hub.lease_seconds': 100}

        # WHEN verification is missing the challenge
        self.client.get(ssn.reverse_fullurl(), data)

        # THEN the verification error schedules a retry
        ssn.refresh_from_db()
        self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=10))

        # WHEN the hub sends a valid challenge after a retry was queued
        self.clock.utcnow.return_value += timedelta(minutes=10)
        with patch.object(subscribe, 'delay') as queued:
            retry_failed()
            queued.assert_called_once_with(pk=ssn.pk, retry=True)
        data['hub.challenge'] = '123'
        self.client.get(ssn.reverse_fullurl(), data)

        # THEN verification clears the retry date
        ssn.refresh_from_db()
        self.assertIsNone(ssn.next_retry_time)

        # AND the queued worker skips the request
        subscribe(pk=ssn.pk, retry=True)
        self.assertEqual(len(responses.calls), 0)

    def test_reset_counters(self):
        # GIVEN a failed subscription waiting to retry
        ssn = make(Subscription,
            subscribe_status='connerror',
            connerror_count=1,
            subscribe_attempt_time=now(),
            next_retry_time=now() + timedelta(minutes=10)
        )

        # WHEN the retry counters are reset
        call_command('websub_reset_counters')

        # THEN the subscription is eligible for an immediate retry
        ssn.refresh_from_db()
        self.assertEqual(ssn.connerror_count, 0)
        self.assertIsNone(ssn.subscribe_attempt_time)
        self.assertIsNone(ssn.next_retry_time)
