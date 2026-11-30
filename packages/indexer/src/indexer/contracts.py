class IndexerError(Exception):
    """A refused request of the leaf modules (parsing, inspection, XLSX query) and the API's own checks
    (authentication, request context). Ingestion services raise `ingestion.errors.IngestionError` instead."""

    def __init__(self, code: str, message: str, status: int = 422, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable
