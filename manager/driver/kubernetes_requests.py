"""Kubernetes requests made while reserving the emulator's pods and Services."""

import json
from collections.abc import Mapping
from time import sleep
from typing import Protocol, TypeVar

from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

CREATE_RETRIES = 3
CREATE_WAIT_SECONDS = 30
Response_co = TypeVar("Response_co", covariant=True)


class CreateResource(Protocol[Response_co]):
    def __call__(self, *, body: Mapping[str, object], namespace: str) -> Response_co: ...


def _quota_conflict(error: ApiException) -> bool:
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


def _retry_delay(error: ApiException, attempt: int) -> float | None:
    if error.status == 429:
        retry_after = error.headers.get("Retry-After") if error.headers else None
        if retry_after is not None:
            try:
                return Retry().parse_retry_after(retry_after)
            except InvalidHeader:
                return None
    elif not _quota_conflict(error):
        return None
    return float(2 ** attempt)


def create_reserved(create: CreateResource[Response_co], *, body: Mapping[str, object], namespace: str) -> Response_co:
    """Retry explicit refusals only. A timeout can mean the POST succeeded."""
    remaining = float(CREATE_WAIT_SECONDS)
    attempt = 0
    while True:
        try:
            return create(body=body, namespace=namespace)
        except ApiException as error:
            delay = _retry_delay(error, attempt)
            if attempt == CREATE_RETRIES or delay is None or delay > remaining:
                raise
            remaining -= delay
            attempt += 1
            sleep(delay)
