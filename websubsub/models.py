import logging
from datetime import datetime, timedelta
from urllib.parse import urljoin
from uuid import uuid4

from django.db.models import (
    Model, CharField, IntegerField, TextField, DateTimeField, UUIDField, BooleanField
)
from django.conf import settings
from django.urls import reverse


logger = logging.getLogger('websubsub.models')

# schedule_retry() uses this as the initial delay after a failure.
# retry_failed() also allows this much time for a queued task to run
# before it can queue another retry for the same subscription.
RETRY_INTERVAL = 600  # seconds


class Subscription(Model):
    class Meta:
        unique_together = ('hub_url', 'topic', 'callback_urlname')

    id = UUIDField(primary_key=True, default=uuid4, editable=False)
    time_created = DateTimeField(auto_now_add=True)
    time_last_event_received = DateTimeField(null=True, blank=True)
    hub_url = TextField()
    topic = TextField()
    callback_urlname = CharField(max_length=200)
    callback_url = TextField(null=True)  # Generated on subscribe
    lease_expiration_time = DateTimeField(null=True, blank=True)
    static = BooleanField(default=False, editable=False)

    STATUS = [
        # TODO: find out if 'requesting' guarantees that subscribe task will be scheduled
        # everywhere throughout the code
        ('requesting', 'scheduled to be requested asap'),
        ('connerror', 'connection error'),
        ('huberror', 'hub returned error'),
        ('verifying', 'waiting for hub to send us subscription confirmation request'),
        ('verifyerror', 'hub sent us malformed subscription confirmation request'),
        # 'verified' status merely means that we sent verification challenge
        # back to the hub. It does not mean that hub approved it and (un)subscribed
        # as was requested.
        ('verified', 'verified')
    ]
    SUBSTATUS = STATUS + [('denied', 'hub denied subscription')]

    subscribe_status = CharField(max_length=20, choices=SUBSTATUS, default='requesting')
    unsubscribe_status = CharField(max_length=20, choices=STATUS, null=True, blank=True)

    connerror_count = IntegerField(default=0)
    huberror_count = IntegerField(default=0)
    verifytimeout_count = IntegerField(default=0)
    verifyerror_count = IntegerField(default=0)

    subscribe_attempt_time = DateTimeField(null=True, blank=True)
    unsubscribe_attempt_time = DateTimeField(null=True, blank=True)

    # retry_failed() skips subscriptions whose next_retry_time is in the future.
    # The workers check it again in defer_request() because another attempt
    # may have moved the deadline since the task was queued.
    next_retry_time = DateTimeField(
        null=True, blank=True,
        help_text='Workers skip requests for this subscription until this time.'
    )

    # schedule_retry() doubles the previous delay after each failure and uses
    # it to calculate next_retry_time. Successful verification and explicit
    # subscribe() or unsubscribe() calls reset the delay to zero.
    retry_delay = IntegerField(
        default=0, null=True, blank=True,
        help_text='The delay in seconds used to calculate the next retry time.'
    )

    # retry_failed() sets this timestamp before queuing a task so concurrent
    # runs do not queue the same retry. save_attempt() clears it after the
    # request, and tasks.save clears it when a callback supersedes the retry.
    retry_queued_at = DateTimeField(
        null=True, blank=True,
        help_text='The time the scheduler reserved this subscription for a retry.'
    )

    def defer_request(self, current: datetime, retry: bool) -> bool:
        """
        Return True if the worker should skip this request to the hub.

        The subscribe and unsubscribe tasks call this after loading the
        subscription and checking which operation is still active. A retry
        queued by retry_failed() can be obsolete by the time the worker runs.
        For example, a callback can change 'verifying' to 'verified' and clear
        retry_queued_at. A retry with no such timestamp must stop here.

        All requests, including those started outside retry_failed(), must
        respect next_retry_time. For example, a second task may start after
        the first recorded a 'huberror' and scheduled a later retry. The
        workers check WEBSUBSUB_VERIFY_WAIT_TIME separately for 'verifying'.

        A future per-hub rate limit could be checked here without changing
        the retry schedule of individual subscriptions.
        """
        if retry and self.retry_queued_at is None:
            return True
        return self.next_retry_time is not None and current < self.next_retry_time

    def schedule_retry(self, attempted_at: datetime) -> None:
        """Double the delay after a failure, starting at ten minutes and capping it at a day."""
        self.retry_delay = min(86400, max(RETRY_INTERVAL, (self.retry_delay or 0) * 2))
        self.next_retry_time = attempted_at + timedelta(seconds=self.retry_delay)

    def save_attempt(self, attempted_at: datetime, status: str) -> None:
        """Save the request outcome and the earliest time for another attempt."""
        # The worker loaded this subscription before sending the POST. While
        # the request was in flight, the user may have cancelled or renewed
        # the subscription. Even if both statuses still match, another attempt
        # may have changed next_retry_time. pending.update() checks all three
        # values in the UPDATE itself so a late response cannot overwrite
        # those changes.
        pending = Subscription.objects.filter(
            pk=self.pk, subscribe_status=self.subscribe_status,
            unsubscribe_status=self.unsubscribe_status, next_retry_time=self.next_retry_time
        )
        # The first accepted request uses the verification wait alone. Another
        # attempt while still verifying means the previous one timed out.
        if status != 'verifying' or (self.unsubscribe_status or self.subscribe_status) == 'verifying':
            self.schedule_retry(attempted_at)
        elif self.retry_delay:
            self.next_retry_time = attempted_at + timedelta(seconds=self.retry_delay)
        else:
            self.next_retry_time = None

        if self.unsubscribe_status is None:
            self.subscribe_status = status
            self.subscribe_attempt_time = attempted_at
        else:
            self.unsubscribe_status = status
            self.unsubscribe_attempt_time = attempted_at

        pending.update(
            callback_url=self.callback_url,
            subscribe_status=self.subscribe_status,
            unsubscribe_status=self.unsubscribe_status,
            subscribe_attempt_time=self.subscribe_attempt_time,
            unsubscribe_attempt_time=self.unsubscribe_attempt_time,
            connerror_count=self.connerror_count,
            huberror_count=self.huberror_count,
            verifytimeout_count=self.verifytimeout_count,
            retry_delay=self.retry_delay,
            retry_queued_at=None,
            next_retry_time=self.next_retry_time
        )

    @classmethod
    def create(cls, topic, urlname, hub=None, static=False):
        from . import tasks
        if not hub and not settings.WEBSUBSUB_DEFAULT_HUB_URL:
            raise Exception('Provide hub or set WEBSUBSUB_DEFAULT_HUB_URL setting.')

        ssn = cls.objects.create(
            topic=topic,
            callback_urlname=urlname,
            hub_url=hub or settings.WEBSUBSUB_DEFAULT_HUB_URL,
            static=static
        )
        ssn._subscriberesult = tasks.subscribe.delay(pk=ssn.pk)
        return ssn

    def subscribe(self, urlname=None):
        """
        Reset error counters and schedule to subscribe.
        """
        from . import tasks
        if self.unsubscribe_status is not None:
            logger.warning(f'Resubscribing {self.pk}. Error counters will reset.')
            self.unsubscribe_status = None

        if urlname:
            self.callback_urlname = urlname

        self.connerror_count = 0
        self.huberror_count = 0
        self.verifyerror_count = 0
        self.verifytimeout_count = 0
        self.next_retry_time = None
        self.retry_delay = 0
        self.retry_queued_at = None
        self.subscribe_status = 'requesting'
        self.subscribe_attempt_time = None
        self.save()

        return tasks.subscribe.delay(pk=self.pk)

    def unsubscribe(self):
        """
        Reset error counters and schedule to unsubscribe.
        """
        from . import tasks

        self.connerror_count = 0
        self.huberror_count = 0
        self.verifyerror_count = 0
        self.verifytimeout_count = 0
        self.next_retry_time = None
        self.retry_delay = 0
        self.retry_queued_at = None
        self.unsubscribe_status = 'requesting'
        self.unsubscribe_attempt_time = None
        self.save()

        return tasks.unsubscribe.delay(pk=self.pk)

    def reverse_url(self):
        return reverse(self.callback_urlname, args=(self.pk,))
    
    def reverse_fullurl(self):
        return urljoin(settings.WEBSUBSUB_OWN_ROOTURL, self.reverse_url())
    
    def update(self, **kwargs):
        """
        Use this method to update and save model instance in single call:

        >>> user.update(email='user@example.com', last_name='Bob')

        is a shortcut for

        >>> user.email = 'user@example.com'
        >>> user.last_name = 'Bob'
        >>> user.save(update_fields=['email', 'last_name'])

        """
        for attr, val in kwargs.items():
            setattr(self, attr, val)

        self.save(update_fields=kwargs)
