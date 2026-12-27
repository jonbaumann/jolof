"""Finding and making tags, shared by the recipe pages and the API."""
from .models import Tag


def get_or_create_tag(label, value):
    """The tag for label:value, whatever its case, made if there isn't one.

    An exact match wins, so tags that already differ only by case stay usable.
    """
    exact = Tag.objects.filter(label=label, value=value).first()
    if exact:
        return exact
    similar = Tag.objects.filter(label__iexact=label, value__iexact=value).order_by('pk').first()
    return similar or Tag.objects.get_or_create(label=label, value=value)[0]
