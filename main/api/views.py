"""API endpoints.

Each view names the permission it needs in `required_permission`, or one for
reading and one for writing with read_write(), which permissions.RolePermission
checks -- the API counterpart of @require.
"""
from datetime import date, timedelta

import requests
from django.contrib.auth import authenticate
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view, inline_serializer
from rest_framework import exceptions, generics, serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import permissions as perms
from .. import planner, recipe_query, safe_fetch, scraping, timezones
from ..models import (
    ApiSession, ApiSettings, Favorite, FreezerItem, MealPlan, Recipe, Tag, UserProfile, WorkspaceItem,
)
from . import recipe_writes
from . import serializers as s
from .authentication import create_session
from .exceptions import Conflict, api_error
from .permissions import ANY_API, read_write
from .throttling import LoginThrottle


def _session_payload(session, user):
    api_settings = ApiSettings.load()
    return {
        'session': session,
        'settings': api_settings,
        'permissions': sorted(perms.api_permissions(user)),
        'expires_at': session.expires_at(api_settings),
    }


# --- Auth --------------------------------------------------------------------

class Login(APIView):
    """Swap a username and password for a session token."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [LoginThrottle]

    @extend_schema(request=s.LoginSerializer, responses={201: s.LoginResponseSerializer},
                   auth=[], tags=['auth'])
    def post(self, request):
        form = s.LoginSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        # authenticate() refuses inactive accounts as well as wrong passwords.
        user = authenticate(request, username=form.validated_data['username'],
                            password=form.validated_data['password'])
        if user is None:
            return Response(api_error('invalid_credentials', 'Wrong username or password.'),
                            status=status.HTTP_400_BAD_REQUEST)
        if not perms.has_any_api_perm(user):
            return Response(api_error('no_api_access', "Your role doesn't include API access."),
                            status=status.HTTP_403_FORBIDDEN)
        if UserProfile.objects.filter(user=user, must_change_password=True).exists():
            return Response(api_error('password_change_required',
                                      'Log in to Jolof in a browser and change your password first.'),
                            status=status.HTTP_403_FORBIDDEN)

        ApiSession.prune()
        session, token = create_session(user, request, form.validated_data.get('client_name', ''))
        payload = _session_payload(session, user)
        payload['token'] = token
        return Response(s.LoginResponseSerializer(payload).data, status=status.HTTP_201_CREATED)


class Logout(APIView):
    """End the session whose token made this request."""

    required_permission = ANY_API

    @extend_schema(request=None, responses={204: None}, tags=['auth'])
    def post(self, request):
        request.auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SessionInfo(APIView):
    """Who the token belongs to, what it can do, and when it runs out."""

    required_permission = ANY_API

    @extend_schema(responses=s.SessionSerializer, tags=['auth'])
    def get(self, request):
        return Response(s.SessionSerializer(_session_payload(request.auth, request.user)).data)


def _validated(serializer_class, request):
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


# --- Recipes -----------------------------------------------------------------

def _flag(request, name):
    return request.query_params.get(name, '').lower() in ('1', 'true', 'yes', 'on')


def _int_param(request, name, low=1, high=5):
    raw = request.query_params.get(name)
    if raw in (None, ''):
        return None
    try:
        value = int(raw)
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        raise exceptions.ValidationError({name: [f'Must be a whole number from {low} to {high}.']})
    return value


RECIPE_VIEWS = tuple(s.RECIPE_SERIALIZERS)
# A names-only page is tiny, so it can be much longer.
NAMES_MAX_PAGE_SIZE = 500

BOOL_FILTERS = ('cooked', 'favorites', 'public', 'vegetarian', 'vegan', 'gluten_free', 'dairy_free')
RATING_FILTERS = {
    'min_rating': 'rating__gte',
    'min_health': 'health__gte',
    'max_complexity': 'complexity__lte',
    'max_effort': 'effort__lte',
}


def _recipe_response(request, pk, status=status.HTTP_200_OK):
    """One recipe in full, as it now is in the database."""
    recipe = Recipe.objects.prefetch_related('tags').get(pk=pk)
    favorite_ids = Favorite.objects.filter(user=request.user, recipe_id=pk).values_list('recipe_id', flat=True)
    context = {'request': request, 'favorite_ids': set(favorite_ids)}
    return Response(s.RecipeFullSerializer(recipe, context=context).data, status=status)


@extend_schema_view(get=extend_schema(
    tags=['recipes'],
    parameters=[
        OpenApiParameter('view', str, enum=RECIPE_VIEWS, default='summary',
                         description='names: id and name only (up to 500 a page). summary: no '
                                     'ingredients, instructions or notes. full: everything.'),
        OpenApiParameter('q', str, description='Search like the recipes page: every word must '
                         'match the name, ingredients, description or a tag. label:value matches a tag.'),
        OpenApiParameter('tag', str, many=True, description='Exact tag as label:value; repeat to '
                         'require several.'),
        *[OpenApiParameter(name, bool, description=desc) for name, desc in (
            ('cooked', 'Only recipes tagged "cooked".'),
            ('favorites', "Only the caller's favorites."),
            ('public', 'Only recipes with a public share link.'),
            ('vegetarian', 'Only vegetarian recipes.'),
            ('vegan', 'Only vegan recipes.'),
            ('gluten_free', 'Only gluten-free recipes.'),
            ('dairy_free', 'Only dairy-free recipes.'),
        )],
        *[OpenApiParameter(name, int, description='1 to 5.') for name in RATING_FILTERS],
        OpenApiParameter('ids', str, description='Comma-separated recipe ids, e.g. 3,17,42.'),
        OpenApiParameter('sort', str, enum=recipe_query.SORT_KEYS, default=recipe_query.DEFAULT_SORT),
    ],
))
class RecipeList(generics.ListAPIView):
    """Search, filter, sort and page through recipes, or add one."""

    required_permission = read_write(perms.API_RECIPE_READ, perms.API_RECIPE_READ_WRITE)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.recipe_view = request.query_params.get('view', 'summary')
        if self.recipe_view not in RECIPE_VIEWS:
            raise exceptions.ValidationError({'view': [f'Must be one of: {", ".join(RECIPE_VIEWS)}.']})
        if self.recipe_view == 'names':
            request.api_max_page_size = NAMES_MAX_PAGE_SIZE

    def get_serializer_class(self):
        return s.RECIPE_SERIALIZERS[getattr(self, 'recipe_view', 'summary')]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['favorite_ids'] = self.favorite_ids
        return context

    @property
    def favorite_ids(self):
        if not hasattr(self, '_favorite_ids'):
            self._favorite_ids = set(
                Favorite.objects.filter(user=self.request.user).values_list('recipe_id', flat=True))
        return self._favorite_ids

    def get_queryset(self):
        request = self.request
        params = request.query_params

        sort_by = params.get('sort', recipe_query.DEFAULT_SORT)
        if not recipe_query.is_sort_key(sort_by):
            raise exceptions.ValidationError(
                {'sort': [f'Must be one of: {", ".join(recipe_query.SORT_KEYS)}.']})

        qs = recipe_query.filter_recipes(
            query=params.get('q', ''),
            cooked_only=_flag(request, 'cooked'),
            favorites_only=_flag(request, 'favorites'),
            public_only=_flag(request, 'public'),
            favorite_ids=self.favorite_ids,
        )
        for flag in ('vegetarian', 'vegan', 'gluten_free', 'dairy_free'):
            if _flag(request, flag):
                qs = qs.filter(**{flag: True})
        for name, lookup in RATING_FILTERS.items():
            value = _int_param(request, name)
            if value is not None:
                qs = qs.filter(**{lookup: value})
        for tag in params.getlist('tag'):
            label, sep, value = tag.partition(':')
            if not sep or not label or not value:
                raise exceptions.ValidationError({'tag': ['Each tag must be label:value, e.g. cuisine:thai.']})
            qs = qs.filter(tags__label__iexact=label, tags__value__iexact=value)
        if params.get('ids'):
            try:
                ids = [int(part) for part in params['ids'].split(',') if part.strip()]
            except ValueError:
                raise exceptions.ValidationError({'ids': ['Must be comma-separated recipe ids.']})
            qs = qs.filter(id__in=ids)

        workspace_ids = ()
        if sort_by.startswith('in-planner'):
            workspace_ids = set(planner.workspace_items(request.user).values_list('recipe_id', flat=True))
        qs = recipe_query.sort_recipes(qs, sort_by, favorite_ids=self.favorite_ids,
                                       workspace_ids=workspace_ids)
        if self.recipe_view != 'names':
            qs = qs.prefetch_related('tags')
        return qs

    @extend_schema(tags=['recipes'], request=s.RecipeCreateSerializer, responses={201: s.RecipeFullSerializer})
    def post(self, request):
        """Add a recipe."""
        recipe = recipe_writes.create(_validated(s.RecipeCreateSerializer, request))
        return _recipe_response(request, recipe.pk, status.HTTP_201_CREATED)


class RecipeDetail(APIView):
    """One recipe, in full."""

    required_permission = read_write(perms.API_RECIPE_READ, perms.API_RECIPE_READ_WRITE)

    @extend_schema(tags=['recipes'], responses=s.RecipeFullSerializer)
    def get(self, request, pk):
        get_object_or_404(Recipe, pk=pk)
        return _recipe_response(request, pk)

    @extend_schema(tags=['recipes'], request=s.RecipeUpdateSerializer, responses=s.RecipeFullSerializer)
    def patch(self, request, pk):
        """Change the fields sent, leaving the rest alone."""
        recipe_writes.update(pk, _validated(s.RecipeUpdateSerializer, request))
        return _recipe_response(request, pk)

    @extend_schema(tags=['recipes'], responses={204: None}, parameters=[
        OpenApiParameter('force', bool, description='Delete it even if it is in a meal plan, workspace or '
                         'freezer. Without this, that answers 409.')])
    def delete(self, request, pk):
        """Delete a recipe for good, and take it out of every planner."""
        recipe_writes.delete(pk, force=_flag(request, 'force'))
        return Response(status=status.HTTP_204_NO_CONTENT)


class RecipeFavorite(APIView):
    """The caller's own favorites. Only takes read access, as on the web: it
    changes nothing anyone else sees."""

    required_permission = perms.API_RECIPE_READ

    @extend_schema(tags=['recipes'], request=None, responses={204: None})
    def put(self, request, pk):
        """Add to your favorites."""
        Favorite.objects.get_or_create(user=request.user, recipe=get_object_or_404(Recipe, pk=pk))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(tags=['recipes'], responses={204: None})
    def delete(self, request, pk):
        """Take out of your favorites."""
        # One at a time, so the audit log hears about it.
        for favorite in Favorite.objects.filter(user=request.user, recipe=get_object_or_404(Recipe, pk=pk)):
            favorite.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class RecipeImport(APIView):
    """Read a recipe off a web page, without saving it."""

    # Makes the server fetch a page, so it takes write access, as on the web.
    required_permission = {'POST': perms.API_RECIPE_READ_WRITE}

    @extend_schema(tags=['recipes'], request=s.RecipeImportSerializer, responses=s.RecipeDraftSerializer)
    def post(self, request):
        url = _validated(s.RecipeImportSerializer, request)['url']
        try:
            found, soup = scraping.fetch_recipe_page(url)
        except safe_fetch.UnsafeURL as e:
            raise exceptions.ValidationError({'url': [str(e)]})
        except requests.HTTPError as e:
            raise exceptions.ValidationError({'url': [f'The site answered {e.response.status_code}.']})
        except requests.RequestException:
            raise exceptions.ValidationError({'url': ["Couldn't reach that site."]})

        # Pages can put anything in these, so only text gets through.
        draft = {name: found[name].strip() if isinstance(found.get(name), str) else ''
                 for name in ('name', 'description', 'ingredients', 'instructions')}
        draft['instructions'] = scraping.clean_instructions(draft['instructions']).strip()
        image_url = scraping.find_recipe_image(soup, url) or ''
        return Response({
            **draft,
            'source_url': url,
            'image_from_url': image_url if image_url.startswith(('http://', 'https://')) else None,
        })


@extend_schema(tags=['recipes'], parameters=[
    OpenApiParameter('q', str, description='Matches the label or value.'),
])
class TagList(generics.ListAPIView):
    """Every tag, with how many recipes carry it -- the values worth filtering on."""

    required_permission = perms.API_RECIPE_READ
    serializer_class = s.TagSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        request.api_default_page_size = 100
        request.api_max_page_size = 500

    def get_queryset(self):
        qs = Tag.objects.annotate(recipe_count=Count('recipes', distinct=True))
        query = self.request.query_params.get('q', '').strip()
        if query:
            qs = qs.filter(Q(label__icontains=query) | Q(value__icontains=query))
        return qs.order_by('label', 'value', 'id')


# --- Meal planner ------------------------------------------------------------

MEAL_PLAN_DEFAULT_DAYS = 14
MEAL_PLAN_MAX_DAYS = 92


def _household(user):
    group = planner.get_user_group(user)
    return s.HouseholdSerializer(group).data if group else None


def _date_param(request, name, default):
    raw = request.query_params.get(name)
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise exceptions.ValidationError({name: ['Must be a date like 2026-10-22.']})


household_field = inline_serializer('Household', {'id': serializers.IntegerField(),
                                                  'name': serializers.CharField()}, allow_null=True)


def _slot_taken(exc, how):
    return Conflict('slot_taken', f'"{exc.entry.display_name}" is already in that slot. '
                    f'Leave out slot to add to the end of the day, or send {how}.',
                    entry=s.MealPlanEntrySerializer(exc.entry).data)


def _day_full():
    return Conflict('day_full', f'That day already has {planner.MAX_MEAL_SLOTS} meals, the most a day can hold.')


@extend_schema_view(get=extend_schema(
    tags=['meal planner'],
    parameters=[
        OpenApiParameter('start', OpenApiTypes.DATE, description="Default: today, in the user's timezone."),
        OpenApiParameter('end', OpenApiTypes.DATE,
                         description=f'Inclusive. Default: {MEAL_PLAN_DEFAULT_DAYS} days from start. '
                                     f'At most {MEAL_PLAN_MAX_DAYS} days after start.'),
    ],
    responses=inline_serializer('MealPlan', {
        'household': household_field,
        'start': serializers.DateField(),
        'end': serializers.DateField(),
        'entries': s.MealPlanEntrySerializer(many=True),
    }),
))
class MealPlanList(APIView):
    """What's planned for each day, for the caller's household (or their own planner)."""

    required_permission = read_write(perms.API_MEALPLAN_READ, perms.API_MEALPLAN_READ_WRITE)

    def get(self, request):
        start = _date_param(request, 'start', timezones.today_for(request.user))
        end = _date_param(request, 'end', start + timedelta(days=MEAL_PLAN_DEFAULT_DAYS - 1))
        if end < start:
            raise exceptions.ValidationError({'end': ['Must not be before start.']})
        if (end - start).days >= MEAL_PLAN_MAX_DAYS:
            raise exceptions.ValidationError({'end': [f'At most {MEAL_PLAN_MAX_DAYS} days after start.']})

        entries = (MealPlan.objects.filter(**planner.owner_filter(request.user),
                                           date__range=[start, end])
                   .select_related('recipe').order_by('date', 'slot'))
        return Response({
            'household': _household(request.user),
            'start': start.isoformat(),
            'end': end.isoformat(),
            'entries': s.MealPlanEntrySerializer(entries, many=True).data,
        })


    @extend_schema(tags=['meal planner'], request=s.MealPlanCreateSerializer,
                   responses={201: s.MealPlanEntrySerializer, 200: s.MealPlanEntrySerializer})
    def post(self, request):
        """Plan a meal. 201 for a new entry, 200 when it replaced one."""
        try:
            entry, created = planner.plan_meal(
                request.user, **_validated(s.MealPlanCreateSerializer, request))
        except planner.SlotTaken as e:
            raise _slot_taken(e, 'replace=true to overwrite it')
        except planner.DayFull:
            raise _day_full()
        return Response(s.MealPlanEntrySerializer(entry).data,
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class MealPlanEntry(APIView):
    """One planned meal."""

    required_permission = {'PATCH': perms.API_MEALPLAN_READ_WRITE, 'DELETE': perms.API_MEALPLAN_READ_WRITE}

    def get_entry(self, request, pk):
        return get_object_or_404(MealPlan, pk=pk, **planner.owner_filter(request.user))

    @extend_schema(tags=['meal planner'], request=s.MealPlanMoveSerializer, responses=inline_serializer(
        'MovedMealPlanEntry', {
            'entry': s.MealPlanEntrySerializer(),
            'swapped_with': s.MealPlanEntrySerializer(allow_null=True),
        }))
    def patch(self, request, pk):
        """Move a meal to another day or slot."""
        entry = self.get_entry(request, pk)
        data = _validated(s.MealPlanMoveSerializer, request)
        day, slot = data.get('date', entry.date), data.get('slot')
        if slot is None and day == entry.date:
            slot = entry.slot  # Already on that day, so there's nowhere to go.
        try:
            entry, other = planner.move_meal(request.user, pk, day, slot=slot, swap=data['swap'])
        except MealPlan.DoesNotExist:
            raise exceptions.NotFound()
        except planner.SlotTaken as e:
            raise _slot_taken(e, 'swap=true to trade places')
        except planner.DayFull:
            raise _day_full()
        return Response({
            'entry': s.MealPlanEntrySerializer(entry).data,
            'swapped_with': s.MealPlanEntrySerializer(other).data if other else None,
        })

    @extend_schema(tags=['meal planner'], responses={204: None})
    def delete(self, request, pk):
        """Take a meal off the plan."""
        self.get_entry(request, pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class _PlannerItems(APIView):
    required_permission = read_write(perms.API_MEALPLAN_READ, perms.API_MEALPLAN_READ_WRITE)
    model = None
    items = None
    serializer_class = None

    def add(self, request):
        item, created = planner.add_item(self.model, request.user,
                                         **_validated(s.PlannedThingSerializer, request))
        return Response(self.serializer_class(item).data,
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def get(self, request):
        return Response({
            'household': _household(request.user),
            'items': self.serializer_class(type(self).items(request.user), many=True).data,
        })


class _PlannerItem(APIView):
    required_permission = {'DELETE': perms.API_MEALPLAN_READ_WRITE}
    model = None

    @extend_schema(tags=['meal planner'], responses={204: None})
    def delete(self, request, pk):
        get_object_or_404(self.model, pk=pk, **planner.owner_filter(request.user)).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(get=extend_schema(tags=['meal planner'], responses=inline_serializer('Workspace', {
    'household': household_field,
    'items': s.WorkspaceItemSerializer(many=True),
})))
class WorkspaceList(_PlannerItems):
    """Recipes and notes staged in the planner's workspace, newest first."""

    model = WorkspaceItem
    items = planner.workspace_items
    serializer_class = s.WorkspaceItemSerializer

    @extend_schema(tags=['meal planner'], request=s.PlannedThingSerializer,
                   responses={201: s.WorkspaceItemSerializer, 200: s.WorkspaceItemSerializer})
    def post(self, request):
        """Add a recipe or some text. 200 when the recipe was already there."""
        return self.add(request)


class WorkspaceEntry(_PlannerItem):
    """Take something out of the workspace."""

    model = WorkspaceItem


@extend_schema_view(get=extend_schema(tags=['meal planner'], responses=inline_serializer('Freezer', {
    'household': household_field,
    'items': s.FreezerItemSerializer(many=True),
})))
class FreezerList(_PlannerItems):
    """What's in the freezer, newest first."""

    model = FreezerItem
    items = planner.freezer_items
    serializer_class = s.FreezerItemSerializer

    @extend_schema(tags=['meal planner'], request=s.PlannedThingSerializer,
                   responses={201: s.FreezerItemSerializer, 200: s.FreezerItemSerializer})
    def post(self, request):
        """Add a recipe or some text. 200 when the recipe was already there."""
        return self.add(request)


class FreezerEntry(_PlannerItem):
    """Take something out of the freezer."""

    model = FreezerItem
