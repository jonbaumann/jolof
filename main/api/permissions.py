"""API permission checks, driven by the same roles as the rest of the app."""
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.permissions import BasePermission

from .. import permissions as perms


class RolePermission(BasePermission):
    """The user's role must grant the view's `required_permission`.

    That's one permission for every method, or a dict naming one per method
    (see read_write). A view or method without one is refused, so forgetting
    to set it fails closed.
    """

    message = "Your role doesn't include API access to this."

    def has_permission(self, request, view):
        if request.method not in view.allowed_methods:
            # Checked here because permissions run first: a 403 would mislead.
            raise MethodNotAllowed(request.method)
        code = getattr(view, 'required_permission', None)
        if isinstance(code, dict):
            # HEAD and OPTIONS only describe what GET (or, without one, any method) does.
            method = request.method
            if method in ('HEAD', 'OPTIONS'):
                method = 'GET' if 'GET' in code else next(iter(code))
            code = code.get(method)
        if code is None:
            return False
        return perms.has_required(request.user, code)


def read_write(read, write):
    """required_permission for a view that reads with GET and writes with the rest."""
    return {'GET': read, 'POST': write, 'PATCH': write, 'DELETE': write}


# A view's required_permission when any one API permission will do.
ANY_API = perms.ANY_API


class HasAnyApiPermission(BasePermission):
    """For the docs pages, which a logged-in browser user opens."""

    def has_permission(self, request, view):
        return perms.has_any_api_perm(request.user)
