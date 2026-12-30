"""What an unexpected exception at a boundary says (contract 1.8): a dependency — a database, the vector store, a
provider — failed (`DEPENDENCY_UNAVAILABLE`), or our own code or stored data did (`INTERNAL_ERROR`). Every place
that turns a caught exception into an `Error` uses this, so a defect is never reported as an outage to wait out."""
import logging

import httpx
import psycopg
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from indexer.contract.errors import Error, make_error
from indexer.contracts import status_cause
from indexer.observability import log_event

LOG = logging.getLogger(__name__)
# The dependency was not reached or could not serve: connection, transport and operational errors of its client.
_UNREACHED = (psycopg.OperationalError, psycopg.InterfaceError, httpx.TransportError, ResponseHandlingException,
              ConnectionError, TimeoutError)


def _dependency_failed(error: BaseException) -> bool:
    if isinstance(error, UnexpectedResponse):  # the vector store answered with an HTTP error
        return status_cause(error.status_code) == "transient"
    return isinstance(error, _UNREACHED)


def error_of(error: BaseException, message: str) -> Error:
    """The contract error of a caught exception: its own when it carries one, else classified as above. An internal
    failure is logged with its stack here, since the caller goes on."""
    found = getattr(error, "error", None)
    if isinstance(found, Error):
        return found
    if _dependency_failed(error):
        return make_error("DEPENDENCY_UNAVAILABLE", message)
    log_event(LOG, "internal failure", logging.ERROR, exc_info=(type(error), error, error.__traceback__),
              error_type=type(error).__name__)
    return make_error("INTERNAL_ERROR", message)
