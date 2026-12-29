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

from .base import BaseTestCase, method_url_body


class RetryLimitTests(BaseTestCase):
    """
    Failed requests wait progressively longer, subject to the hub's Retry-After
    and the configured limit for each failure type.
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

        # WHEN the periodic task runs twice before its workers start
        with patch.object(subscribe, 'delay') as sub, patch.object(unsubscribe, 'delay') as unsub:
            retry_failed()
            retry_failed()

            # THEN only the connection failure below its limit is queued, once
            sub.assert_called_once_with(pk=allowed.pk, retry=True)

            # AND the expired cancellation is queued separately, once
            unsub.assert_called_once_with(pk=expired.pk, retry=True)

    def test_retry_after_seconds(self):
        # GIVEN a hub that asks us to wait an hour
        sub = make(Subscription, hub_url='http://hub.io', callback_urlname='wscallback')
        responses.add('POST', 'http://hub.io', status=429, headers={'Retry-After': '3600'})
        responses.add('POST', 'http://hub.io', status=202)
        subscribe(pk=sub.pk)

        # AND pending cancellations at this hub and another one
        waiting = make(Subscription, hub_url='http://hub.io', unsubscribe_status='requesting')
        make(Subscription, hub_url='http://other.io', unsubscribe_status='connerror')
        responses.add('POST', 'http://other.io', status=202)

        # WHEN a queued cancellation runs during the pause
        self.clock.utcnow.return_value += timedelta(seconds=3599)
        unsubscribe(pk=waiting.pk)

        # AND the counters are reset before the periodic task runs
        call_command('websub_reset_counters')
        retry_failed()

        # THEN only the other hub receives a new request
        self.assertEqual([c.request.url for c in responses.calls],
                         ['http://hub.io/', 'http://other.io/'])

        # WHEN the hub's wait expires
        self.clock.utcnow.return_value += timedelta(seconds=1)
        retry_failed()

        # THEN the original subscription and deferred cancellation are both sent
        self.assertCountEqual([method_url_body(c)[2]['hub.mode'] for c in responses.calls[2:]],
                              [['subscribe'], ['unsubscribe']])

    @override_settings(USE_TZ=False)
    def test_retry_after_date(self):
        # GIVEN a hub that asks us to wait longer than the local one-day cap
        self.clock.now.return_value = self.clock.utcnow.return_value
        ssn = make(Subscription, hub_url='http://hub.io', unsubscribe_status='requesting')
        responses.add('POST', 'http://hub.io', status=503,
                      headers={'Retry-After': 'Fri, 03 Jan 2020 00:00:00 GMT'})

        # WHEN the hub rejects the cancellation
        unsubscribe(pk=ssn.pk)

        # THEN the retry waits until the requested date
        ssn.refresh_from_db()
        self.assertEqual(ssn.next_retry_time, now() + timedelta(days=2))

    def test_retry_after_cannot_shorten_backoff(self):
        # GIVEN subscriptions whose next wait would exceed a day
        headers = ('1', '-10', 'invalid', 'Wed, 01 Jan 1997 00:00:00 GMT')
        for i, header in enumerate(headers):
            ssn = make(Subscription,
                hub_url=f'http://hub{i}.io',
                callback_urlname='wscallback',
                retry_delay=76800
            )

            # WHEN the hub supplies a short, invalid or expired Retry-After
            responses.add('POST', ssn.hub_url, status=429, headers={'Retry-After': header})
            subscribe(pk=ssn.pk)

            # THEN the local wait is capped at one day
            ssn.refresh_from_db()
            self.assertEqual(ssn.huberror_count, 1)
            self.assertEqual(ssn.next_retry_time, now() + timedelta(days=1))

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

    def test_verification_resets_backoff(self):
        # GIVEN a subscription awaiting verification
        ssn = make(Subscription, callback_urlname='wscallback', subscribe_status='verifying')
        data = {'hub.topic': ssn.topic, 'hub.mode': 'subscribe', 'hub.lease_seconds': 100}

        # WHEN verification is missing the challenge
        self.client.get(ssn.reverse_fullurl(), data)

        # THEN the verification error schedules a retry
        ssn.refresh_from_db()
        self.assertEqual(ssn.next_retry_time, now() + timedelta(minutes=10))

        # WHEN the hub sends a valid challenge
        data['hub.challenge'] = '123'
        self.client.get(ssn.reverse_fullurl(), data)

        # THEN verification clears the delay and the pending retry
        ssn.refresh_from_db()
        self.assertEqual(ssn.retry_delay, 0)
        self.assertIsNone(ssn.next_retry_time)

    def test_reset_counters(self):
        # GIVEN a failed subscription waiting to retry
        ssn = make(Subscription,
            subscribe_status='connerror',
            connerror_count=1,
            next_retry_time=now() + timedelta(minutes=10),
            retry_delay=600
        )

        # WHEN the retry counters are reset
        call_command('websub_reset_counters')

        # THEN the subscription is eligible for an immediate retry
        ssn.refresh_from_db()
        self.assertEqual(ssn.retry_delay, 0)
        self.assertIsNone(ssn.next_retry_time)
