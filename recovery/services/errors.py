"""A refused function call with its HTTP status, result code and public data.

Raised by the M3/M4 services after their transaction has ended (so effects
that must persist, such as an honored STOP, are committed) and mapped to a
structured JSON error by ``views.kipps_function``.
"""


class ApiRefused(Exception):
    def __init__(self, status, code, data=None, escalate=None):
        super().__init__(code)
        self.status, self.code, self.data = status, code, data or {}
        # (EscalationReason value, summary) when the refusal must also open a
        # retailer case (done by the caller, outside the refused transaction).
        self.escalate = escalate
