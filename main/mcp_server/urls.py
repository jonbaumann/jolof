"""Mounted at the site root: apps look for the .well-known addresses there.

Only the parts of django-oauth-toolkit that MCP needs. Its own urls module also
has pages for registering apps and inspecting tokens, which are left out.
"""
from django.urls import include, path
from oauth2_provider import views as toolkit

from .. import permissions as perms
from .oauth import ConsentView
from .views import endpoint, when_enabled

_resource_metadata = when_enabled(toolkit.OAuthProtectedResourceMetadataView.as_view())

# The toolkit looks its addresses up under this namespace.
_oauth = ([
    path('.well-known/oauth-authorization-server', when_enabled(toolkit.OAuthServerMetadataView.as_view()),
         name='oauth-server-metadata'),
    path('.well-known/oauth-protected-resource', _resource_metadata, name='oauth-resource-metadata'),
    path('.well-known/oauth-protected-resource/mcp', _resource_metadata, name='oauth-resource-metadata-mcp'),
    path('oauth/authorize/', when_enabled(perms.require(perms.ANY_API)(ConsentView.as_view())), name='authorize'),
    path('oauth/token/', when_enabled(toolkit.TokenView.as_view()), name='token'),
    path('oauth/revoke/', when_enabled(toolkit.RevokeTokenView.as_view()), name='revoke-token'),
], 'oauth2_provider')

urlpatterns = [
    path('mcp', endpoint, name='mcp'),
    path('', include(_oauth)),
]
