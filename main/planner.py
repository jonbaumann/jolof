"""Whose meal planner a user sees (their household's, or their own), and the
rules for changing it.

Shared by the planner pages and the API, so both work the same way.
"""
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Max

from .models import FreezerItem, MealPlan, MealPlanGroup, WorkspaceItem

# Maximum number of meals a single day can hold.
MAX_MEAL_SLOTS = 6


def get_user_group(user):
    """The user's household, or None when they have a planner of their own."""
    return MealPlanGroup.objects.filter(profiles__user=user).first()


def owner_filter(user):
    """Filter kwargs selecting the user's planner rows (meal plans, workspace, freezer)."""
    group = get_user_group(user)
    return {'group': group} if group else {'user': user, 'group': None}


def workspace_items(user):
    return WorkspaceItem.objects.filter(**owner_filter(user)).select_related('recipe')


def freezer_items(user):
    # Freezer items are scoped identically to workspace items (group-or-personal).
    return FreezerItem.objects.filter(**owner_filter(user)).select_related('recipe')


# --- Changing the planner ----------------------------------------------------

class DayFull(Exception):
    """The day already holds MAX_MEAL_SLOTS meals."""


class SlotTaken(Exception):
    """Something is already planned there, and the caller didn't ask to replace or swap it."""

    def __init__(self, entry):
        super().__init__(str(entry))
        self.entry = entry


def _locked_owner(user):
    """owner_filter, holding a lock on that planner until the transaction ends.

    Two people adding a meal at once would otherwise both see the same free
    slot. no_key, so it doesn't hold up rows that merely refer to the owner.
    """
    owner = owner_filter(user)
    if owner['group']:
        MealPlanGroup.objects.select_for_update(no_key=True).get(pk=owner['group'].pk)
    else:
        User.objects.select_for_update(no_key=True).get(pk=user.pk)
    return owner


def _next_slot(owner, date):
    last = MealPlan.objects.filter(date=date, **owner).aggregate(m=Max('slot'))['m']
    return (last or 0) + 1


def _check_room(owner, date):
    if MealPlan.objects.filter(date=date, **owner).count() >= MAX_MEAL_SLOTS:
        raise DayFull()


@transaction.atomic
def plan_meal(user, date, slot=None, recipe=None, custom_text='', replace=False):
    """Put a recipe or some text on a day. Returns (entry, created).

    No slot means a new one at the end of the day. A filled slot raises
    SlotTaken unless `replace`, and a new one on a full day raises DayFull.
    """
    owner = _locked_owner(user)
    if slot is not None:
        entry = MealPlan.objects.filter(date=date, slot=slot, **owner).first()
        if entry:
            if not replace:
                raise SlotTaken(entry)
            entry.recipe = recipe
            entry.custom_text = custom_text
            entry.save()
            return entry, False
    _check_room(owner, date)
    if slot is None:
        slot = _next_slot(owner, date)
    return MealPlan.objects.create(date=date, slot=slot, recipe=recipe, custom_text=custom_text,
                                   user=user, group=owner['group']), True


@transaction.atomic
def move_meal(user, pk, date, slot=None, swap=False):
    """Move one of the user's entries. Returns (entry, the entry it swapped with or None).

    No slot means a new one at the end of the day. A filled slot raises
    SlotTaken unless `swap`, which trades the two entries' places. Raises
    MealPlan.DoesNotExist if the entry isn't in the user's planner.
    """
    owner = _locked_owner(user)
    entry = MealPlan.objects.get(pk=pk, **owner)
    if (entry.date, entry.slot) == (date, slot):
        return entry, None

    other = None
    if slot is not None:
        other = MealPlan.objects.filter(date=date, slot=slot, **owner).first()
    if other and not swap:
        raise SlotTaken(other)
    if not other:
        if date != entry.date:
            _check_room(owner, date)
        if slot is None:
            slot = _next_slot(owner, date)

    old_date, old_slot = entry.date, entry.slot
    if other:
        # Out of the way first: the two can't share a slot even for a moment.
        MealPlan.objects.filter(pk=other.pk).update(slot=-other.pk)
    entry.date, entry.slot = date, slot
    entry.save()
    if other:
        other.date, other.slot = old_date, old_slot
        other.save()
    return entry, other


@transaction.atomic
def add_item(model, user, recipe=None, custom_text=''):
    """Add to the workspace or freezer (`model` says which). Returns (item, created).

    A recipe is only ever there once, so adding it again returns the one
    already there. Custom text may repeat.
    """
    owner = _locked_owner(user)
    if recipe:
        existing = model.objects.filter(recipe=recipe, **owner).first()
        if existing:
            return existing, False
    return model.objects.create(recipe=recipe, custom_text=custom_text,
                                user=user, group=owner['group']), True
