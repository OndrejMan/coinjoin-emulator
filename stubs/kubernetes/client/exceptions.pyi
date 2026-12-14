from collections.abc import Mapping

class ApiException(Exception):
    status: int | None
    body: str | bytes | None
    headers: Mapping[str, str] | None
