"""Kubernetes requests made while reserving the emulator's pods and Services."""

import json
from time import sleep

from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

CREATE_RETRIES = 3
CREATE_WAIT_SECONDS = 30


def _quota_conflict(error):
    if error.status != 409:
        return False
    try:
        status = json.loads(error.body or "")
    except ValueError:
        return False
    if not isinstance(status, dict) or status.get("reason") != "Conflict":
        return False
    details = status.get("details")
    return isinstance(details, dict) and details.get("kind") == "resourcequotas"


def _retry_delay(error, attempt):
    if error.status == 429:
        try:
            delay = Retry().get_retry_after(error) if error.headers else None
        except InvalidHeader:
            return None
        if delay is not None:
            return delay
    elif not _quota_conflict(error):
        return None
    return 2 ** attempt


def create_reserved(create, *, body, namespace):
    """Retry explicit refusals only. A timeout can mean the POST succeeded."""
    remaining = CREATE_WAIT_SECONDS
    for attempt in range(CREATE_RETRIES + 1):
        try:
            return create(body=body, namespace=namespace)
        except ApiException as error:
            delay = _retry_delay(error, attempt)
            if attempt == CREATE_RETRIES or delay is None or delay > remaining:
                raise
            remaining -= delay
            sleep(delay)
