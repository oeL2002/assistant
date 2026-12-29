"""What the domain functions raise. The message is written for whoever asked:
the Claude tools show it as text, the API puts it in the error body."""


class DomainError(Exception):
    code = "invalid_request"


class Invalid(DomainError):
    pass


class NotFound(DomainError):
    code = "not_found"


class Conflict(DomainError):
    code = "conflict"
