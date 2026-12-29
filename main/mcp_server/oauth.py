"""Logging in to the MCP server: OAuth, with Jolof as its own login server.

django-oauth-toolkit does the protocol. This adds Jolof's rules to it: who may
connect, and what ends a connection.
"""
from urllib.parse import urlparse

from django.contrib.auth.models import User
from django.db.models.signals import post_save, pre_save
from oauth2_provider.models import get_access_token_model, get_grant_model, get_refresh_token_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.views import AuthorizationView

from .. import permissions as perms
from ..models import McpSettings
from . import connections

SCOPE = 'jolof'


def may_connect(user):
    """MCP takes the same role permissions as the API it's built on."""
    return bool(user and user.is_active and perms.has_any_api_perm(user))


class JolofOAuth2Validator(OAuth2Validator):
    """Won't renew a connection that's gone unused too long, or for someone who
    could no longer make one."""

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        return (super().validate_refresh_token(refresh_token, client, request, *args, **kwargs)
                and not connections.is_idle(request.refresh_token_instance)
                and may_connect(request.user))


class ConsentView(AuthorizationView):
    """The "let this agent use Jolof as you?" page."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Shown to the user, because the agent's name is only what it calls itself.
        host = urlparse(self.oauth2_data.get('redirect_uri') or '').hostname
        context['redirect_host'] = host
        context['idle_days'] = McpSettings.load().idle_timeout_days
        context['redirects_to_this_computer'] = host in ('localhost', '127.0.0.1', '::1')
        return context


def user_for_token(token, resource):
    """The user an access token belongs to, or None if it isn't good for `resource`."""
    access_token = OAuth2Validator()._load_access_token(token)
    if access_token is None or not access_token.is_valid([SCOPE]):
        return None
    # The toolkit reads "no resource" as "good anywhere"; here it's refused.
    if not access_token.resource or not access_token.allows_audience(resource):
        return None
    user = access_token.user
    return user if user and user.is_active else None


def disconnect_all(user):
    """End every connection the user has made."""
    # Refresh tokens first: they're what an agent would get new access tokens with.
    for model in (get_refresh_token_model(), get_access_token_model(), get_grant_model()):
        model.objects.filter(user=user).delete()


# --- A changed password ends every connection, as it does API sessions --------

def _note_password_change(sender, instance, raw=False, **kwargs):
    instance._password_changed = not raw and bool(instance.pk) and (
        User.objects.filter(pk=instance.pk).exclude(password=instance.password).exists())


def _disconnect_on_password_change(sender, instance, **kwargs):
    if getattr(instance, '_password_changed', False):
        disconnect_all(instance)
        instance._password_changed = False


def connect_signals():
    pre_save.connect(_note_password_change, sender=User, dispatch_uid='mcp-note-password-change')
    post_save.connect(_disconnect_on_password_change, sender=User, dispatch_uid='mcp-disconnect')
