"""Compatibility alias package for the ice-report withdrawal governance subsystem.

The canonical implementation lives in :mod:`ice_climb_rank.ice_report_recall`;
this package re-exports its public surface so callers using the
``ice_report_vault`` naming convention resolve the same service.
"""

from ..ice_report_recall import *  # noqa: F401,F403
from ..ice_report_recall import (  # noqa: F401
    IceConditionReport,
    IceReportRecallError,
    IceReportRecallService,
    IceReportVaultService,
    PitchScoreVerdict,
    ReadingIngestReceipt,
    ReportReading,
    ScoreAdjudication,
    WithdrawalReceipt,
)
