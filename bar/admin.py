from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import ValidationError
from django.db import transaction
from unfold.admin import ModelAdmin, TabularInline
from unfold.forms import (
    AdminPasswordChangeForm,
    UserChangeForm,
    UserCreationForm,
)

from bar.models import (
    AuditLog,
    BarIngredient,
    BarSupplier,
    Staff,
    Drink,
    DrinkIngredient,
    DrinksCategory,
    Order,
    OrderItem,
    StockMovement,
)
from bar.permissions import (
    sync_staff_group,
    StaffActionNotAllowedError,
    count_active_owners,
    lock_active_owners,
    validate_can_change_role,
    validate_can_delete_staff,
)


def _validate_staff_admin_change(
        actor: Staff,
        previous: Staff,
        *,
        new_role: str,
        new_is_superuser: bool,
        new_is_active: bool,
) -> None:
    if (
        not actor.is_superuser
        and new_is_superuser != previous.is_superuser
    ):
        raise StaffActionNotAllowedError(
            "Only superusers can change superuser status."
        )
    if (
        actor.pk == previous.pk
        and previous.is_superuser
        and not new_is_superuser
    ):
        raise StaffActionNotAllowedError(
            "You cannot revoke your own superuser status"
        )
    validate_can_change_role(actor, previous, new_role)

    was_active_owner = previous.is_active and previous.is_owner
    will_be_active_owner = new_is_active and (
        new_is_superuser or new_role == Staff.Role.OWNER
    )
    if (
        was_active_owner
        and not will_be_active_owner
        and count_active_owners(exclude_pk=previous.pk) == 0
    ):
        raise StaffActionNotAllowedError(
            "Cannot remove or deactivate the last active owner"
        )


class StaffAdminChangeForm(UserChangeForm):
    def clean(self):
        cleaned_data = super().clean()
        actor = getattr(self, "_actor", None)
        if actor is not None and self.instance.pk:
            previous = Staff.objects.get(pk=self.instance.pk)
            try:
                _validate_staff_admin_change(
                    actor,
                    previous,
                    new_role=cleaned_data.get("role", previous.role),
                    new_is_superuser=cleaned_data.get(
                        "is_superuser",
                        previous.is_superuser,
                    ),
                    new_is_active=cleaned_data.get(
                        "is_active",
                        previous.is_active
                    ),
                )
            except StaffActionNotAllowedError as exc:
                raise ValidationError(str(exc)) from exc
        return cleaned_data


@admin.register(Staff)
class StaffAdmin(UserAdmin, ModelAdmin):
    form = StaffAdminChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm

    list_display = UserAdmin.list_display + ("staff_id", "role")
    list_filter = UserAdmin.list_filter + ("role",)
    fieldsets = UserAdmin.fieldsets + (
        ("Additional info", {"fields": ("staff_id", "role")}),
    )
    add_fieldsets = UserAdmin.add_fieldsets + (
        (
            "Additional info",
            {
                "fields": (
                    "first_name",
                    "last_name",
                    "staff_id",
                    "role",
                )
            },
        ),
    )

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        sync_staff_group(form.instance)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser and "is_superuser" not in readonly:
            readonly.append("is_superuser")
        return tuple(readonly)

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            if change:
                lock_active_owners()
                previous = Staff.objects.select_for_update().get(pk=obj.pk)
                _validate_staff_admin_change(
                    request.user,
                    previous,
                    new_role=obj.role,
                    new_is_superuser=obj.is_superuser,
                    new_is_active=obj.is_active,
                )
            elif obj.is_superuser and not request.user.is_superuser:
                raise StaffActionNotAllowedError(
                    "Only superusers can change superuser status"
                )
            super().save_model(request, obj, form, change)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(
            request,
            obj=obj,
            change=change,
            **kwargs,
        )

        class RequestAwareForm(form_class):
            _actor = request.user

        return RequestAwareForm

    def delete_model(self, request, obj):
        with transaction.atomic():
            lock_active_owners()
            target = Staff.objects.select_for_update().get(pk=obj.pk)
            validate_can_delete_staff(request.user, target)
            target.is_active = False
            target.save(update_fields=["is_active"])

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            lock_active_owners()
            for target in queryset.select_for_update().order_by("pk"):
                validate_can_delete_staff(request.user, target)
                target.is_active = False
                target.save(update_fields=["is_active"])

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BarSupplier)
class BarSupplierAdmin(ModelAdmin):
    list_display = ("name", "phone", "email", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "phone")


@admin.register(BarIngredient)
class BarIngredientAdmin(ModelAdmin):
    list_display = (
        "name",
        "unit",
        "stock_quantity",
        "cost_per_unit",
        "min_stock_threshold",
        "supplier",
    )
    list_filter = ("unit", "supplier")
    search_fields = ("name",)
    readonly_fields = ("stock_quantity", "cost_per_unit")


@admin.register(DrinksCategory)
class DrinksCategoryAdmin(ModelAdmin):
    list_display = ("name", "is_alcohol")
    list_filter = ("is_alcohol",)
    search_fields = ("name",)


class DrinkIngredientInline(TabularInline):
    model = DrinkIngredient
    extra = 1
    autocomplete_fields = ("ingredient",)


@admin.register(Drink)
class DrinkAdmin(ModelAdmin):
    list_display = (
        "name",
        "category",
        "price",
        "volume_ml",
        "target_food_cost_pct",
        "is_active",
    )
    search_fields = ("name",)
    list_filter = ("category", "is_active")
    inlines = [DrinkIngredientInline]


class OrderItemInline(TabularInline):
    model = OrderItem
    extra = 0
    can_delete = False
    readonly_fields = (
        "drink",
        "quantity",
        "unit_price_snapshot",
        "unit_cost_snapshot",
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyLedgerAdmin(ModelAdmin):
    """Base admin for immutable append-only ledger and audit models."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(ReadOnlyLedgerAdmin):
    list_display = (
        "id",
        "table_number",
        "status",
        "bartender",
        "total_revenue_snapshot",
        "total_cost_snapshot",
        "paid_at",
        "created_at",
    )
    list_filter = ("status", "is_paid", "created_at")
    search_fields = ("table_number", "bartender__username")
    readonly_fields = (
        "table_number",
        "status",
        "is_paid",
        "bartender",
        "version",
        "paid_at",
        "total_revenue_snapshot",
        "total_cost_snapshot",
        "closed_by",
        "override_by",
    )
    inlines = [OrderItemInline]


@admin.register(StockMovement)
class StockMovementAdmin(ReadOnlyLedgerAdmin):
    list_display = (
        "created_at",
        "movement_type",
        "ingredient",
        "quantity_delta",
        "balance_after",
        "total_cost",
        "shortfall_quantity",
        "performed_by",
    )
    list_filter = ("movement_type", "created_at")
    search_fields = ("ingredient__name", "reason", "performed_by__username")
    list_select_related = ("ingredient", "performed_by", "order")


@admin.register(AuditLog)
class AuditLogAdmin(ReadOnlyLedgerAdmin):
    list_display = (
        "created_at",
        "action",
        "actor",
        "target_model",
        "target_id",
        "ip_address",
    )
    list_filter = ("action", "created_at")
    search_fields = (
        "action",
        "target_model",
        "target_id",
        "actor__username",
    )
    list_select_related = ("actor",)
