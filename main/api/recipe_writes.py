"""Creating, changing and deleting recipes on behalf of an API client."""
import secrets

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import exceptions, serializers

from .. import scraping
from ..models import FreezerItem, MealPlan, Recipe, WorkspaceItem
from ..tags import get_or_create_tag
from .exceptions import Conflict

# Request fields stored under another name.
_RENAMED = {'source_url': 'url'}
_NOT_COLUMNS = {'tags', 'add_tags', 'remove_tags', 'image_from_url', 'expected_updated_at'}
_DIETARY = ('gluten_free', 'dairy_free', 'vegetarian', 'vegan')


def _fetch_image(url):
    try:
        image = scraping.download_image(url)
    except scraping.ImageError as e:
        raise exceptions.ValidationError({'image_from_url': [str(e)]})
    # Storage overwrites on a repeated name, and "photo.jpg" is likely to
    # repeat, so don't let another recipe's picture be replaced by this one.
    extension = image.content_type.rpartition('/')[2]
    image.name = f'recipe-{secrets.token_hex(8)}.{extension}'
    return image


def _delete_image_file(name):
    """Remove a stored picture, unless another recipe turns out to share it."""
    if name and not Recipe.objects.filter(image=name).exists():
        Recipe._meta.get_field('image').storage.delete(name)


def _apply(recipe, data, image):
    """Put the validated fields on the recipe and save it. Call inside a transaction."""
    for name, value in data.items():
        if name not in _NOT_COLUMNS:
            setattr(recipe, _RENAMED.get(name, name), value)
    if 'image_from_url' in data:
        recipe.image = image or ''
    recipe.save()
    if 'tags' in data:
        recipe.tags.set([get_or_create_tag(*pair) for pair in data['tags']])
    for label, value in data.get('remove_tags', ()):
        recipe.tags.remove(*recipe.tags.filter(label__iexact=label, value__iexact=value))
    recipe.tags.add(*[get_or_create_tag(*pair) for pair in data.get('add_tags', ())])


def create(data):
    image = _fetch_image(data['image_from_url']) if data.get('image_from_url') else None
    # As the web form does: a box nobody ticked is a "no".
    recipe = Recipe(description='', notes='', url='', **dict.fromkeys(_DIETARY, False))
    with transaction.atomic():
        _apply(recipe, data, image)
    return recipe


def _check_unchanged(recipe, expected):
    if expected is not None and recipe.updated_at != expected:
        raise Conflict('recipe_changed', 'The recipe has changed since you read it. Read it again and retry.',
                       updated_at=serializers.DateTimeField().to_representation(recipe.updated_at))


def update(pk, data):
    expected = data.get('expected_updated_at')
    # Before fetching a picture, which is slow, and again below once it's locked.
    _check_unchanged(get_object_or_404(Recipe, pk=pk), expected)
    image = _fetch_image(data['image_from_url']) if data.get('image_from_url') else None

    with transaction.atomic():
        recipe = get_object_or_404(Recipe.objects.select_for_update(), pk=pk)
        _check_unchanged(recipe, expected)
        old_image = recipe.image.name if recipe.image else ''
        _apply(recipe, data, image)
    if 'image_from_url' in data:
        _delete_image_file(old_image)
    return recipe


def delete(pk, force):
    with transaction.atomic():
        recipe = get_object_or_404(Recipe.objects.select_for_update(), pk=pk)
        if not force:
            # Every household's, not just the caller's: deleting takes them all.
            used = {
                'meal_plans': MealPlan.objects.filter(recipe=recipe).count(),
                'workspaces': WorkspaceItem.objects.filter(recipe=recipe).count(),
                'freezers': FreezerItem.objects.filter(recipe=recipe).count(),
            }
            if any(used.values()):
                raise Conflict(
                    'recipe_in_use',
                    'This recipe is in a meal plan, workspace or freezer, and would be removed from there '
                    'too. Send force=true to delete it anyway.', used_in=used)
        recipe.delete()
