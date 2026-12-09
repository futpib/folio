from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    since: date | None = None
    until: date | None = None

    @model_validator(mode="after")
    def date_range(self):
        if bool(self.since) != bool(self.until):
            raise ValueError("Flex backfills require both since and until")
        if self.since and not 1 <= (self.until - self.since).days <= 365:
            raise ValueError("Flex backfills cover 1-365 days; until is exclusive")
        return self


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=512)
    resource: str
    occurred_at: str | None = None
    data: dict[str, Any]


class SnapshotScope(BaseModel):
    resource: str
    market: str
    refreshed: bool
    status: Literal["complete", "incomplete", "denied"]


class Snapshot(BaseModel):
    records: list[Record]
    resources: list[str]
    complete: bool
    coverage: str
    account_identity: str | None = None
    credential_identity: str | None = None
    scopes: list[SnapshotScope] | None = None
    warnings: list[str] = Field(default_factory=list)


class ConnectorError(Exception):
    """A safe, fixed message that may be returned to an API client."""

    code = "connector_failed"
    retry_after = 300


class LoginRequired(ConnectorError):
    code = "login_required"


class SchemaChanged(ConnectorError):
    code = "schema_changed"


class RateLimited(ConnectorError):
    code = "rate_limited"

    def __init__(self, retry_after: int = 300):
        super().__init__("Provider rate limit reached; sync is paused.")
        self.retry_after = max(60, min(retry_after, 86400))


def money(value: Any, currency: Any) -> dict[str, str]:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise SchemaChanged("Provider returned an invalid amount.") from None
    if not amount.is_finite() or not isinstance(currency, str) or len(currency) != 3:
        raise SchemaChanged("Provider returned an invalid amount or currency.")
    return {"amount": str(amount), "currency": currency.upper()}


def timestamp(value: Any) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # An unzoned provider timestamp remains source data, not a guessed UTC time.
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(UTC).isoformat()
    except ValueError:
        return None
