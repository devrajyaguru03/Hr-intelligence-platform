"""Expected application failures shared across adapters and API handlers."""


class ApplicationError(Exception):
    """Base for expected application failures."""


class AuthenticationRequired(ApplicationError):
    """The request does not carry a valid access token."""


class PermissionDenied(ApplicationError):
    """The verified caller lacks current membership or a required capability."""


class InaccessibleObject(ApplicationError):
    """Object is missing, revoked or outside the verified scope."""


class UnsupportedMetric(ApplicationError):
    """Metric or requested grouping is unavailable in the scoped catalog."""


class ReportLimitExceeded(ApplicationError):
    """The report needs narrower filters to fit the aggregate row budget."""


class UnsupportedUpload(ApplicationError):
    """Uploaded content is not an accepted PDF."""


class UploadTooLarge(ApplicationError):
    """Upload exceeds the configured byte limit."""


class ProviderUnavailable(ApplicationError):
    """An external provider is temporarily unavailable."""


class QuestionOverloaded(ApplicationError):
    """Question admission exceeded a configured resource bound."""


class QuestionDeadlineExceeded(ApplicationError):
    """The request's useful-work deadline expired."""


class LeaseLost(ApplicationError):
    """The worker no longer holds the current lease."""


class InvalidRetrieval(ApplicationError):
    """Search text or result limits violate the bounded retrieval contract."""


class IncompatibleEmbedding(ApplicationError):
    """The query vector cannot be compared with the configured index profile."""
