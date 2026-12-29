"""The /mcp endpoint. It answers only to OAuth access tokens, never the browser session."""
import functools

from asgiref.sync import async_to_sync
from django.conf import settings
from django.http import Http404, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django_stateless_mcp import mcp_view

from . import connections, oauth
from .tools import server

_serve = async_to_sync(mcp_view(server))


def when_enabled(view):
    """404 unless the MCP server is turned on."""
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        if not connections.is_on():
            raise Http404
        return view(request, *args, **kwargs)
    return wrapped


def _bearer_token(request):
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    return token.strip() if scheme.lower() == 'bearer' else ''


def _login_needed(had_token):
    """The 401 that sends an agent off to log in, saying where to start."""
    response = JsonResponse({'error': 'invalid_token', 'error_description': 'Log in to Jolof.'}, status=401)
    challenge = (f'Bearer resource_metadata="{settings.MCP_BASE_URL}/.well-known/oauth-protected-resource/mcp"'
                 f', scope="{oauth.SCOPE}"')
    if had_token:
        challenge += ', error="invalid_token"'
    response['WWW-Authenticate'] = challenge
    return response


@csrf_exempt  # No cookies are read, so there's nothing for a forged request to borrow.
@when_enabled
def endpoint(request):
    token = _bearer_token(request)
    user = oauth.user_for_token(token, connections.address()) if token else None
    if user is None:
        return _login_needed(bool(token))
    if not oauth.may_connect(user):
        return JsonResponse({'error': 'no_api_access',
                             'error_description': "Your role doesn't include API access."}, status=403)
    request.user = user
    return _serve(request)
