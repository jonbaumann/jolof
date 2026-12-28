"""How API responses look.

Recipes come in three sizes, picked with ?view= on the list endpoint, so a
client (an AI agent, say) can scan the whole library cheaply and only pull
the long fields -- ingredients, instructions, notes -- for the recipes it
wants.
"""
from typing import Optional

from django.core.validators import URLValidator
from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from ..models import FreezerItem, MealPlan, MealPlanGroup, Recipe, Tag, WorkspaceItem


class RecipeNameSerializer(serializers.ModelSerializer):
    class Meta:
        model = Recipe
        fields = ['id', 'name']


class RecipeSummarySerializer(serializers.ModelSerializer):
    # Dietary flags are tick boxes: unset means "no", never "unknown".
    gluten_free = serializers.SerializerMethodField()
    dairy_free = serializers.SerializerMethodField()
    vegetarian = serializers.SerializerMethodField()
    vegan = serializers.SerializerMethodField()
    tags = serializers.SerializerMethodField(help_text='Tags as "label:value" strings.')
    is_favorite = serializers.SerializerMethodField(help_text="In the caller's favorites.")

    class Meta:
        model = Recipe
        fields = [
            'id', 'name', 'slug', 'description',
            'rating', 'complexity', 'effort', 'health',
            'gluten_free', 'dairy_free', 'vegetarian', 'vegan',
            'tags', 'is_favorite', 'is_public',
        ]

    def get_gluten_free(self, obj) -> bool:
        return bool(obj.gluten_free)

    def get_dairy_free(self, obj) -> bool:
        return bool(obj.dairy_free)

    def get_vegetarian(self, obj) -> bool:
        return bool(obj.vegetarian)

    def get_vegan(self, obj) -> bool:
        return bool(obj.vegan)

    def get_tags(self, obj) -> list[str]:
        return [f'{tag.label}:{tag.value}' for tag in obj.tags.all()]

    def get_is_favorite(self, obj) -> bool:
        return obj.id in self.context.get('favorite_ids', ())


class RecipeFullSerializer(RecipeSummarySerializer):
    source_url = serializers.CharField(source='url', allow_null=True,
                                       help_text='Where the recipe came from.')
    image_url = serializers.SerializerMethodField()
    web_url = serializers.SerializerMethodField(help_text='The recipe page in Jolof.')

    class Meta(RecipeSummarySerializer.Meta):
        fields = RecipeSummarySerializer.Meta.fields + [
            'ingredients', 'instructions', 'notes',
            'source_url', 'image_url', 'web_url', 'created_at', 'updated_at',
        ]

    def get_image_url(self, obj) -> Optional[str]:
        return obj.image.url if obj.image else None

    def get_web_url(self, obj) -> str:
        path = reverse('recipe-detail', args=[obj.slug])
        request = self.context.get('request')
        return request.build_absolute_uri(path) if request else path


RECIPE_SERIALIZERS = {
    'names': RecipeNameSerializer,
    'summary': RecipeSummarySerializer,
    'full': RecipeFullSerializer,
}


class TagSerializer(serializers.ModelSerializer):
    recipe_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Tag
        fields = ['id', 'label', 'value', 'recipe_count']


class RecipeRefSerializer(serializers.ModelSerializer):
    class Meta:
        model = Recipe
        fields = ['id', 'name', 'slug']


class HouseholdSerializer(serializers.ModelSerializer):
    class Meta:
        model = MealPlanGroup
        fields = ['id', 'name']


class MealPlanEntrySerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='display_name')
    recipe = RecipeRefSerializer(allow_null=True)

    class Meta:
        model = MealPlan
        fields = ['id', 'date', 'slot', 'name', 'recipe', 'custom_text']


class WorkspaceItemSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='display_name')
    recipe = RecipeRefSerializer(allow_null=True)

    class Meta:
        model = WorkspaceItem
        fields = ['id', 'name', 'recipe', 'custom_text', 'created_at']


class FreezerItemSerializer(WorkspaceItemSerializer):
    class Meta(WorkspaceItemSerializer.Meta):
        model = FreezerItem


# --- What write requests may contain -----------------------------------------

class StrictSerializer(serializers.Serializer):
    """Refuses fields it doesn't know, rather than quietly ignoring them, so a
    misspelt or read-only field can't look as though it was saved."""

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = {name: ['Unknown or read-only field.'] for name in data if name not in self.fields}
            if unknown:
                raise serializers.ValidationError(unknown)
        return super().to_internal_value(data)


@extend_schema_field({'type': 'array', 'items': {'type': 'string', 'example': 'cuisine:thai'}})
class TagsField(serializers.Field):
    """A list of "label:value" strings, as a list of (label, value) pairs."""

    def to_internal_value(self, data):
        if not isinstance(data, list):
            raise serializers.ValidationError('Must be a list of tags, e.g. ["cuisine:thai"].')
        pairs = []
        for tag in data:
            label, _, value = tag.partition(':') if isinstance(tag, str) else ('', '', '')
            label, value = label.strip(), value.strip()
            # A comma separates tags in the web form, so a tag can't hold one.
            if not label or not value or ',' in tag or '\x00' in tag:
                raise serializers.ValidationError(
                    f'Each tag must be label:value without commas, e.g. cuisine:thai. Got: {tag!r}.')
            if len(label) > 100 or len(value) > 100:
                raise serializers.ValidationError('Labels and values are limited to 100 characters each.')
            pairs.append((label, value))
        return pairs


def _text(**kwargs):
    return serializers.CharField(required=False, allow_blank=True, allow_null=True, **kwargs)


def _score():
    return serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=5,
                                    help_text='1 to 5, or null for unrated.')


def _web_address():
    return URLValidator(schemes=['http', 'https'], message='Must be a full http or https address.')


class RecipeCreateSerializer(StrictSerializer):
    name = serializers.CharField(max_length=100)
    ingredients = serializers.CharField()
    instructions = serializers.CharField()
    description = _text()
    notes = _text()
    source_url = _text(max_length=1000, validators=[_web_address()],
                       help_text='Where the recipe came from.')
    rating = _score()
    complexity = _score()
    effort = _score()
    health = _score()
    gluten_free = serializers.BooleanField(required=False)
    dairy_free = serializers.BooleanField(required=False)
    vegetarian = serializers.BooleanField(required=False)
    vegan = serializers.BooleanField(required=False)
    tags = TagsField(required=False, help_text='The complete list. Tags that don\'t exist yet are created.')
    image_from_url = serializers.CharField(
        required=False, allow_null=True, max_length=2000, validators=[_web_address()],
        help_text='A picture for Jolof to download and keep. null removes the current one.')

    def validate(self, attrs):
        # The web form stores blanks, not nulls, for empty text.
        for name in ('description', 'notes', 'source_url'):
            if name in attrs:
                attrs[name] = attrs[name] or ''
        return attrs


class RecipeUpdateSerializer(RecipeCreateSerializer):
    """Only the fields sent are changed."""

    name = serializers.CharField(max_length=100, required=False)
    ingredients = serializers.CharField(required=False)
    instructions = serializers.CharField(required=False)
    add_tags = TagsField(required=False, help_text='Tags to add, keeping the rest.')
    remove_tags = TagsField(required=False, help_text='Tags to take off, keeping the rest.')
    expected_updated_at = serializers.DateTimeField(
        required=False, help_text='The updated_at you last read. If the recipe has changed since, '
                                  'nothing is saved and the answer is 409.')

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if 'tags' in attrs and ('add_tags' in attrs or 'remove_tags' in attrs):
            raise serializers.ValidationError(
                {'tags': ['Send either tags, or add_tags and remove_tags, not both.']})
        if not set(attrs) - {'expected_updated_at'}:
            raise serializers.ValidationError('Send at least one field to change.')
        return attrs


class RecipeImportSerializer(StrictSerializer):
    url = serializers.CharField(max_length=1000, validators=[_web_address()])


class RecipeDraftSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField()
    ingredients = serializers.CharField()
    instructions = serializers.CharField()
    source_url = serializers.CharField()
    image_from_url = serializers.CharField(allow_null=True)


class PlannedThingSerializer(StrictSerializer):
    """A recipe or some free text: what a planner, workspace or freezer entry holds."""

    recipe_id = serializers.PrimaryKeyRelatedField(
        queryset=Recipe.objects.all(), required=False, source='recipe',
        error_messages={'does_not_exist': 'There is no recipe with id {pk_value}.'})
    custom_text = serializers.CharField(required=False, max_length=200)

    def validate(self, attrs):
        if ('recipe' in attrs) == ('custom_text' in attrs):
            raise serializers.ValidationError('Send either recipe_id or custom_text.')
        return attrs


def _slot(help_text):
    return serializers.IntegerField(required=False, min_value=1, max_value=1000, help_text=help_text)


class MealPlanCreateSerializer(PlannedThingSerializer):
    date = serializers.DateField()
    slot = _slot('Leave out to add to the end of the day.')
    replace = serializers.BooleanField(required=False, default=False,
                                       help_text='Overwrite whatever is in that slot.')

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs['replace'] and 'slot' not in attrs:
            raise serializers.ValidationError({'replace': ['Say which slot to replace.']})
        return attrs


class MealPlanMoveSerializer(StrictSerializer):
    date = serializers.DateField(required=False)
    slot = _slot('Leave out to go to the end of the new day.')
    swap = serializers.BooleanField(required=False, default=False,
                                    help_text='Trade places with whatever is in that slot.')

    def validate(self, attrs):
        if 'date' not in attrs and 'slot' not in attrs:
            raise serializers.ValidationError('Send a date, a slot, or both.')
        if attrs['swap'] and 'slot' not in attrs:
            raise serializers.ValidationError({'swap': ['Say which slot to swap with.']})
        return attrs


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(style={'input_type': 'password'}, trim_whitespace=False)
    client_name = serializers.CharField(
        required=False, allow_blank=True, max_length=100,
        help_text='Shown on the session lists, e.g. "jolof-mcp".')


class SessionSerializer(serializers.Serializer):
    """The caller's own session, as login and auth/session/ describe it."""
    user = serializers.SerializerMethodField()
    permissions = serializers.ListField(child=serializers.CharField())
    token_prefix = serializers.CharField(source='session.token_prefix')
    client_name = serializers.CharField(source='session.client_name')
    created_at = serializers.DateTimeField(source='session.created_at')
    last_used_at = serializers.DateTimeField(source='session.last_used_at')
    idle_timeout_minutes = serializers.IntegerField(source='settings.idle_timeout_minutes',
                                                    help_text='0 means no idle timeout.')
    expires_at = serializers.DateTimeField(
        allow_null=True, help_text='When the session ends if it goes unused; each request pushes it back. '
                                   'Null when there is no idle timeout.')

    def get_user(self, obj) -> dict:
        user = obj['session'].user
        return {'id': user.id, 'username': user.username}


class LoginResponseSerializer(SessionSerializer):
    token = serializers.CharField(help_text='Send as "Authorization: Bearer <token>". Shown only once.')
