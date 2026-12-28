from functools import wraps
import json

from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import Group
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _

from bar.models import Staff

OWNER_ROLES = (Staff.Role.OWNER,)
MANAGER_ROLES = (Staff.Role.OWNER, Staff.Role.MANAGER)
ALL_ROLES = (
    Staff.Role.OWNER,
    Staff.Role.MANAGER,
    Staff.Role.BARTENDER,
)

ROLE_GROUP_NAMES = {
    Staff.Role.OWNER: "Owners",
    Staff.Role.MANAGER: "Managers",
    Staff.Role.BARTENDER: "Bartenders",
}

DEFAULT_DENIED_MESSAGE = _(
    "You do not have permission to perform this action."
)


class StaffActionNotAllowedError(Exception):
    """Raised when a staff update or deletion violates safety invariants."""


def user_has_role(user, allowed_roles) -> bool:
    """Return True if user is superuser or has one of allowed_roles."""
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser:
        return True
    return user.role in allowed_roles


def htmx_forbidden_response(
    request,
    message: str = DEFAULT_DENIED_MESSAGE,
) -> HttpResponse:
    """Return HTTP 403 tailored for HTMX toast or full HTML page."""
    text_message = str(message)
    if getattr(request, "htmx", False):
        response = HttpResponse(
            text_message,
            status=403,
            content_type="text/plain; charset=utf-8",
        )
        trigger_payload = {
            "showToast": {"level": "error", "message": text_message}
        }
        response["HX-Trigger"] = json.dumps(trigger_payload)
        return response
    return render(
        request,
        "403.html",
        {"error_message": text_message},
        status=403,
    )


class RoleRequiredMixin(LoginRequiredMixin):
    """Restrict CBV access to authenticated users with matching bar roles."""

    allowed_roles: tuple[str, ...] = ()
    permission_denied_message = DEFAULT_DENIED_MESSAGE

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not user_has_role(request.user, self.allowed_roles):
            return htmx_forbidden_response(
                request,
                self.permission_denied_message,
            )
        return super().dispatch(request, *args, **kwargs)


def role_required(*allowed_roles, message: str | None = None):
    """Restrict FBV access to authenticated users with matching bar roles."""
    denied_message = message or DEFAULT_DENIED_MESSAGE

    def decorator(view_func):
        @wraps(view_func)
        def wrapped_view(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if not user_has_role(request.user, allowed_roles):
                return htmx_forbidden_response(request, denied_message)
            return view_func(request, *args, **kwargs)

        return wrapped_view

    return decorator


def sync_staff_group(staff: Staff) -> Group:
    """Ensure bartender belongs only to the Django Group matching its role."""
    group_name = ROLE_GROUP_NAMES.get(staff.role, "Bartenders")
    target_group, _ = Group.objects.get_or_create(name=group_name)
    other_group_names = [
        name for name in ROLE_GROUP_NAMES.values() if name != group_name
    ]
    staff.groups.remove(
        *Group.objects.filter(name__in=other_group_names)
    )
    staff.groups.add(target_group)
    return target_group


def lock_active_owners() -> list[int]:
    """Lock all active owners/superusers rows in PK order inside transaction"""
    queryset = (
        Staff.objects.filter(is_active=True)
        .filter(Q(role=Staff.Role.OWNER) | Q(is_superuser=True))
        .order_by("pk")
    )
    if transaction.get_connection().in_atomic_block:
        queryset = queryset.select_for_update()
    return list(queryset.values_list("pk", flat=True))


def count_active_owners(exclude_pk: int | None = None) -> int:
    """Count active owners/superusers, locking their rows in a transaction."""
    owner_ids = lock_active_owners()
    if exclude_pk is not None:
        return sum(1 for owner_id in owner_ids if owner_id != exclude_pk)
    return len(owner_ids)


def validate_can_delete_staff(
    actor: Staff,
    target: Staff,
) -> None:
    """Prevent self-deletion and deletion of the last active owner."""
    if actor.pk == target.pk:
        raise StaffActionNotAllowedError(
            "You cannot deactivate your own account."
        )
    if target.is_owner and count_active_owners(exclude_pk=target.pk) == 0:
        raise StaffActionNotAllowedError(
            "Cannot deactivate the last active owner."
        )


def validate_can_change_role(
    actor: Staff,
    target: Staff,
    new_role: str,
) -> None:
    """Prevent self-role-change and demoting the last active owner."""
    if actor.pk == target.pk and new_role != target.role:
        raise StaffActionNotAllowedError("You cannot change your own role.")
    if (
        target.is_owner
        and new_role != Staff.Role.OWNER
        and not target.is_superuser
        and count_active_owners(exclude_pk=target.pk) == 0
    ):
        raise StaffActionNotAllowedError(
            "Cannot demote the last active owner."
        )
