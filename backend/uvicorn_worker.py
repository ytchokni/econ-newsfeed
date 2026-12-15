"""Gunicorn worker that suppresses uvicorn's ``Server`` version banner (W3).

Production serves the API with
``gunicorn ... --worker-class backend.uvicorn_worker.NoServerHeaderUvicornWorker``.

uvicorn adds its ``Server: uvicorn`` response header at the protocol layer,
*before* any ASGI/Starlette middleware runs and outside the application's
control (the protocol prepends its ``default_headers`` to whatever the app
returns). An in-app middleware can therefore only *append* a second ``Server``
header, never remove uvicorn's — leaving the version banner on the wire for any
client that reads the first value. Disabling ``server_header`` at the worker
stops the banner at the source; the API's ``add_security_headers`` middleware
then sets a single, generic ``Server`` value.
"""
from uvicorn.workers import UvicornWorker


class NoServerHeaderUvicornWorker(UvicornWorker):
    """UvicornWorker variant that does not advertise the server software."""

    CONFIG_KWARGS = {**UvicornWorker.CONFIG_KWARGS, "server_header": False}
