from __future__ import annotations


class InsufficientDiskSpaceError(RuntimeError):
    """Raised when free disk space is below planned download size."""


class MergeSpaceError(InsufficientDiskSpaceError):
    def __init__(self, required: int):
        self.required = required
        super().__init__(
            f"Not enough free space to merge segments. Need {required} bytes including reserve."
        )


class _StallError(RuntimeError):
    """Raised when transfer throughput drops below min_speed_bps for stall_seconds."""


class _ChecksumError(RuntimeError):
    """Raised when SHA-256 verification fails."""


class _CancelledError(RuntimeError):
    """Raised when a download run is cancelled."""


class _RangeUnsupportedError(RuntimeError):
    """Raised when server ignores Range header (200 instead of 206)."""


class _IfRangeMismatch(_RangeUnsupportedError):
    """A conditional range request returned the complete representation."""


class _SegmentFailedError(RuntimeError):
    """Raised when segmented downloads exhausted per-segment retries."""


class _ReadabilityError(RuntimeError):
    """Raised when optional readability validation rejects a file."""


class _Cooling(RuntimeError):
    pass
