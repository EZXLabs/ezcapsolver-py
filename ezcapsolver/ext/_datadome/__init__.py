"""The DataDome challenge workflow.

The client method calls the entry point in ``workflow``, which is imported on
first use, and ``session`` sends the browser-side requests. The other modules
only read or build text — page classification, challenge script extraction,
request headers, and the submission verdict — so each one can be tested
without a server.
"""

from .models import DataDomeChallenge, DataDomeCookie

__all__ = ["DataDomeChallenge", "DataDomeCookie"]
