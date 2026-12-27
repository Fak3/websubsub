"""Shared retry limits for subscribing and unsubscribing."""

from django.conf import settings
from django.db.models import Q


def retries_left(limit, count):
    return 'unlimited' if limit is None else max(0, limit - count)


def retryable(operation, deadline):
    def failed(status, counter, limit):
        filters = {operation + '_status': status}
        if limit is not None:
            filters[counter + '__lt'] = limit
        return Q(**filters)

    verifying = failed('verifying', 'verifytimeout_count', settings.WEBSUBSUB_MAX_VERIFY_RETRIES)
    timed_out = Q(**{operation + '_attempt_time__lt': deadline})
    return (
        (verifying & timed_out)
        | failed('connerror', 'connerror_count', settings.WEBSUBSUB_MAX_CONNECT_RETRIES)
        | failed('huberror', 'huberror_count', settings.WEBSUBSUB_MAX_HUB_ERROR_RETRIES)
        | failed('verifyerror', 'verifyerror_count', settings.WEBSUBSUB_MAX_VERIFY_RETRIES)
    )
