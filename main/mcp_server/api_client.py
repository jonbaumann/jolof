"""Calls REST API views from inside the app, on behalf of an MCP tool.

Tools go through the API rather than the models, so they get its permission
checks, validation and conflict rules. Nothing goes over the network: the view
is called as a function, with a request made up for it here.
"""
import io
import json
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest, QueryDict
from mcp.server.mcpserver.exceptions import ToolError
from rest_framework.authentication import BaseAuthentication
from rest_framework.renderers import JSONRenderer

from .. import audit


class _InternalRequest(HttpRequest):
    """An API request made by this module, already tied to a user."""

    def __init__(self, user, method, body=None):
        super().__init__()
        self.mcp_user = user
        self.method = method
        # Links in answers are built from these. The MCP request's own would
        # say http when TLS ends at a proxy.
        site = urlsplit(settings.MCP_BASE_URL)
        self.META = {'HTTP_HOST': site.netloc}
        self._site_scheme = site.scheme
        self._read_started = False
        if body is not None:
            content = json.dumps(body).encode()
            self.META.update(CONTENT_TYPE='application/json', CONTENT_LENGTH=str(len(content)))
            self._stream = io.BytesIO(content)

    def _get_scheme(self):
        return self._site_scheme


class _InternalAuthentication(BaseAuthentication):
    """Trusts the user on an _InternalRequest, which no HTTP client can send."""

    def authenticate(self, request):
        http_request = request._request
        if not isinstance(http_request, _InternalRequest):
            return None
        audit.set_actor(http_request.mcp_user)
        return http_request.mcp_user, None


def _error_message(error):
    """The API's message, naming the fields at fault when there are any."""
    fields = error.get('fields')
    if not fields:
        return error['message']
    return ' '.join(' '.join(messages) if name == 'non_field_errors' else f'{name}: {" ".join(messages)}'
                    for name, messages in fields.items())


def call(method, view_class, user, params=None, body=None, **kwargs):
    """Call an API view as `user`. Returns (its answer as plain data, the status).

    An API error becomes a ToolError, which the AI app shows to the model as a
    failed call along with the message.
    """
    request = _InternalRequest(user, method, body)
    query = QueryDict(mutable=True)
    for name, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = 'true' if value else 'false'
        query.setlist(name, value if isinstance(value, list) else [value])
    request.GET = query

    response = view_class.as_view(authentication_classes=[_InternalAuthentication])(request, **kwargs)
    # Through JSON and back, so dates and the like come out as the API sends them.
    data = json.loads(JSONRenderer().render(response.data) or 'null')
    if response.status_code >= 400:
        raise ToolError(_error_message(data['error']))
    return data, response.status_code
