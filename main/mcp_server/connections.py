"""Whether the MCP server is on, and which agents are connected to it."""
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.contrib.auth.models import User
from django.http import Http404
from django.utils import timezone
from oauth2_provider.models import clear_expired, get_refresh_token_model

from ..models import McpSettings


def address():
    """Where agents connect, or '' when the server hasn't been given its address."""
    return f'{settings.MCP_BASE_URL}/mcp' if settings.MCP_BASE_URL else ''


def is_on():
    return bool(settings.MCP_BASE_URL) and McpSettings.load().enabled


@dataclass
class Connection:
    """One agent a user has let in: a chain of refresh tokens, each replacing the last."""

    pk: int  # The newest refresh token's.
    user: User
    agent_name: str
    last_active: datetime  # When it last got tokens. It does that about hourly while in use.
    ends: datetime


def _ends(token, timeout):
    # Counted from when its last access token ran out, which is as close as we
    # know to when it was last used.
    return token.access_token.expires + timeout


def is_idle(token):
    """Whether a live refresh token has gone unused past the timeout."""
    return _ends(token, McpSettings.load().idle_timeout) <= timezone.now()


def active(user=None):
    """The live connections, `user`'s or everyone's, most recently active first."""
    timeout = McpSettings.load().idle_timeout
    get_refresh_token_model().objects.filter(
        revoked=None, access_token__expires__lte=timezone.now() - timeout).delete()
    clear_expired()
    tokens = (get_refresh_token_model().objects
              .filter(revoked=None, access_token__isnull=False)
              .select_related('user', 'application', 'access_token').order_by('-created'))
    if user is not None:
        tokens = tokens.filter(user=user)
    return [Connection(pk=token.pk, user=token.user, agent_name=token.application.name, last_active=token.created,
                       ends=_ends(token, timeout)) for token in tokens]


def disconnect(pk, user=None):
    """End a connection, by any of its refresh tokens: the agent may have swapped the
    listed one for a newer one since the page was loaded. 404 if it isn't `user`'s."""
    model = get_refresh_token_model()
    token = model.objects.filter(pk=pk, **({'user': user} if user else {})).first()
    if token is None:
        raise Http404
    model.revoke_family(token.token_family)
