"""Custom exception types for transfer-restriction-reconstruction."""

from __future__ import annotations


class TRRError(Exception):
    """Base error for transfer-restriction-reconstruction."""


class ValidationError(ValueError, TRRError):
    """Raised when input data, schema, or state transitions violate invariants."""


class InputContractError(ValidationError):
    """Raised when external JSON/CSV inputs or query parameters violate the contract."""


class ChainIntegrityError(ValidationError):
    """Raised when an exception-record amendment chain violates integrity rules."""


class VerificationError(RuntimeError, TRRError):
    """Raised when strict verification, comparison, or manifest checks fail."""
