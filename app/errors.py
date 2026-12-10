"""Shared error types for the CPIO multi-segment workbench."""

from __future__ import annotations


class ArchiveError(Exception):
    """Raised when an uploaded/sample archive fails validation.

    The whole import is rejected; no version is published and the server
    keeps running with all previously published versions untouched.
    """

    def __init__(
        self,
        reason: str,
        *,
        code: str = "archive_error",
        segment: int | None = None,
        offset: int | None = None,
        source_offset: int | None = None,
        field: str | None = None,
        expected: str | None = None,
        got: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code
        self.segment = segment
        self.offset = offset
        self.source_offset = source_offset
        self.field = field
        self.expected = expected
        self.got = got

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "reason": self.reason,
            "segment": self.segment,
            "offset": self.offset,
            "offset_hex": (
                f"0x{self.offset:x}" if isinstance(self.offset, int) else None
            ),
            "source_offset": self.source_offset,
            "source_offset_hex": (
                f"0x{self.source_offset:x}"
                if isinstance(self.source_offset, int)
                else None
            ),
            "field": self.field,
            "expected": self.expected,
            "got": self.got,
        }


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail or {}
