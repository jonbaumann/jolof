"""Calls REST API views from inside the app, on behalf of an MCP tool.

Tools go through the API rather than the models, so they get its permission
checks, validation and conflict rules. Nothing goes over the network: the view
is called as a function, with a request made up for it here.
"""
import json

from django.http import HttpRequest, QueryDict
from mcp.server.mcpserver.exceptions import ToolError
from rest_framework.authentication import BaseAuthentication
from rest_framework.renderers import JSONRenderer

from .. import audit

# What the API needs to know about the connection, to build absolute links.
_HOST_KEYS = ('HTTP_HOST', 'SERVER_NAME', 'SERVER_PORT', 'REMOTE_ADDR', 'wsgi.url_scheme')


class _InternalRequest(HttpRequest):
    """An API request made by this module, already tied to a user."""

    def __init__(self, user, source):
        super().__init__()
        self.mcp_user = user
        self.META = {key: source.META[key] for key in _HOST_KEYS if key in source.META}


class _InternalAuthentication(BaseAuthentication):
    """Trusts the user on an _InternalRequest, which no HTTP client can send."""

    def authenticate(self, request):
        http_request = request._request
        if not isinstance(http_request, _InternalRequest):
            return None
        audit.set_actor(http_request.mcp_user)
        return http_request.mcp_user, None


def get(view_class, source, params=None, **kwargs):
    """GET an API view as `source`'s user, and return its answer as plain data.

    `source` is the MCP request. An API error becomes a ToolError, which the
    AI app shows to the model as a failed call along with the message.
    """
    request = _InternalRequest(source.user, source)
    request.method = 'GET'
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
        raise ToolError(data['error']['message'])
    return data
