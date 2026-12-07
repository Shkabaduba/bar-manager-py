from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import DecimalField, ExpressionWrapper, F, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views import generic
from django.views.decorators.http import require_POST

from bar.forms import OrderCreateForm, OrderForceCloseForm
from bar.middleware import get_client_ip
from bar.models import Drink, Order
from bar.permissions import htmx_forbidden_response
from bar.services.analytics import get_dashboard_snapshot
from bar.services.costing import calculate_drinks_costing_map
from bar.services.exceptions import (
    BarServiceError,
    InsufficientStockError,
)
from bar.services.orders import (
    FINAL_ORDER_STATUSES,
    add_order_item,
    cancel_order,
    close_and_pay_order,
    create_order,
    remove_order_item,
    set_order_item,
    toggle_assign_order as toggle_assign_order_service,
)
from bar.views.mixins import (
    HtmxPartialTemplateMixin,
    add_htmx_toast,
    is_htmx,
    is_htmx_partial,
)


def _parse_optional_int(
        raw_value: str | None,
        *,
        error_message: str | None = None,
) -> int | None:
    if raw_value is None:
        return None
    stripped = str(raw_value).strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError as exc:
        raise BarServiceError(
            error_message or _("Invalid order version.")
        ) from exc


def _parse_required_int(
        raw_value: str | None,
        *,
        error_message: str,
) -> int:
    value = _parse_optional_int(raw_value, error_message=error_message)
    if value is None:
        raise BarServiceError(error_message)
    return value


def _order_detail_queryset():
    return Order.objects.select_related(
        "bartender",
        "closed_by",
        "override_by",
    ).prefetch_related(
        "drinks__category",
        "items__drink__category",
    )


def _build_order_pos_context(
    order: Order,
    *,
    actor=None,
    deficits=None,
    force_close_form: OrderForceCloseForm | None = None,
) -> dict:
    order_items = list(
        order.items.select_related("drink__category").order_by("id")
    )
    if order.status == Order.Status.PAID:
        order_total = order.total_revenue_snapshot
    else:
        order_total = sum(
            (
                (order_item.unit_price_snapshot or order_item.drink.price)
                * order_item.quantity
                for order_item in order_items
            ),
            Decimal("0.00"),
        )

    menu_drinks = list(
        Drink.objects.filter(is_active=True)
        .select_related("category")
        .prefetch_related("recipe_items__ingredient")
        .order_by("category__name", "name")
    )
    menu_costing_map = calculate_drinks_costing_map(menu_drinks)
    for drink in menu_drinks:
        drink.costing = menu_costing_map[drink.pk]

    is_order_mutable = (
        order.status not in FINAL_ORDER_STATUSES and not order.is_paid
    )
    can_modify_items = is_order_mutable and (
        actor is None
        or actor.can_manage_bar
        or order.bartender_id in (None, actor.pk)
    )
    can_pay_order = is_order_mutable and (
        actor is None
        or actor.can_manage_bar
        or order.bartender_id == actor.pk
    )
    return {
        "order": order,
        "order_items": order_items,
        "order_total": order_total,
        "menu_drinks": menu_drinks,
        "menu_costing_map": menu_costing_map,
        "is_order_mutable": is_order_mutable,
        "can_modify_items": can_modify_items,
        "can_pay_order": can_pay_order,
        "deficits": tuple(deficits) if deficits else (),
        "force_close_form": force_close_form
        or OrderForceCloseForm(initial={"expected_version": order.version}),
    }


def _render_order_pos_htmx(
    request,
    order_id: int,
    *,
    toast_level: str,
    toast_message: str,
    deficits=None,
    force_close_form: OrderForceCloseForm | None = None,
    status: int = 200,
    include_kpi_oob: bool = False,
) -> HttpResponse:
    order = get_object_or_404(_order_detail_queryset(), pk=order_id)
    context = _build_order_pos_context(
        order,
        actor=request.user,
        deficits=deficits,
        force_close_form=force_close_form,
    )
    context["include_kpi_oob"] = include_kpi_oob
    context["snapshot"] = (
        get_dashboard_snapshot() if include_kpi_oob else None
    )
    response = render(
        request,
        "bar/partials/order_pos_htmx_response.html",
        context,
        status=status,
    )
    if status >= 400:
        response["HX-Retarget"] = "#order-pos-workspace"
        response["HX-Reswap"] = "outerHTML"
    return add_htmx_toast(
        response,
        level=toast_level,
        message=toast_message,
    )


def _pos_response(
        request,
        pk: int,
        *,
        level: str,
        message: str,
        include_kpi_oob: bool = False,
        flash_message: bool = True,
) -> HttpResponse:
    if is_htmx_partial(request):
        return _render_order_pos_htmx(
            request,
            pk,
            toast_message=message,
            toast_level=level,
            include_kpi_oob=include_kpi_oob,
        )
    if flash_message:
        getattr(messages, level)(request, message)
    return redirect("bar:order-detail", pk=pk)


def _render_pos_error_page(
        request,
        pk: int,
        *,
        level: str,
        message: str,
        status: int,
        deficits=None,
        force_close_form: OrderForceCloseForm | None = None,
) -> HttpResponse:
    if is_htmx_partial(request):
        return _render_order_pos_htmx(
            request,
            pk,
            toast_level=level,
            toast_message=message,
            deficits=deficits,
            force_close_form=force_close_form,
            status=status,
        )
    order = get_object_or_404(_order_detail_queryset(), pk=pk)
    getattr(messages, level)(request, message)
    context = _build_order_pos_context(
        order,
        actor=request.user,
        deficits=deficits,
        force_close_form=force_close_form,
    )
    response = render(request, "bar/order_detail.html", context, status=status)
    if is_htmx(request):
        return add_htmx_toast(response, level=level, message=message)
    return response


def pos_action(view_func):

    @login_required
    @require_POST
    @wraps(view_func)
    def wrapper(request, pk, *args, **kwargs):
        try:
            return view_func(request, pk, *args, **kwargs)
        except (Order.DoesNotExist, Drink.DoesNotExist) as exc:
            raise Http404("Order or drink not found") from exc
        except PermissionDenied as exc:
            return htmx_forbidden_response(request, str(exc))
        except BarServiceError as exc:
            return _pos_response(
                request,
                pk,
                level="error",
                message=str(exc),
            )
    return wrapper


class OrderListView(
    HtmxPartialTemplateMixin,
    LoginRequiredMixin,
    generic.ListView,
):
    model = Order
    context_object_name = "order_list"
    template_name = "bar/order_list.html"
    partial_template_name = "bar/partials/order_table.html"
    paginate_by = 10

    def get_queryset(self):
        line_total_expr = ExpressionWrapper(
            F("items__quantity") * F("items__unit_price_snapshot"),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        )
        queryset = (
            Order.objects.select_related("bartender", "closed_by")
            .annotate(
                items_count=Coalesce(Sum("items__quantity"), 0),
                calculated_total=Coalesce(
                    Sum(line_total_expr),
                    Value(Decimal("0.00")),
                    output_field=DecimalField(
                        max_digits=14,
                        decimal_places=2,
                    ),
                ),
            )
            .order_by("-created_at")
        )
        status_param = self.request.GET.get("status", "").strip()
        if status_param == "ACTIVE":
            queryset = queryset.filter(
                status__in=[Order.Status.OPEN, Order.Status.IN_PROGRESS]
            )
        elif status_param in Order.Status.values:
            queryset = queryset.filter(status=status_param)

        if self.request.GET.get("mine", "").strip() == "1":
            queryset = queryset.filter(bartender=self.request.user)
        return queryset

    def get_context_data(self, *, object_list=None, **kwargs):
        context = super().get_context_data(object_list=object_list, **kwargs)
        context["status_choices"] = Order.Status.choices
        context["selected_status"] = self.request.GET.get("status", "")
        context["create_order_form"] = OrderCreateForm()
        return context


@login_required
def order_create_view(request):
    """Create a new table order and redirect to its POS detail screen."""
    form = OrderCreateForm(request.POST or None)
    htmx_partial = is_htmx_partial(request)

    if request.method == "POST":
        if form.is_valid():
            bartender = (
                request.user
                if form.cleaned_data.get("assign_to_me")
                else None
            )
            order = create_order(
                table_number=form.cleaned_data["table_number"],
                bartender=bartender,
            )
            created_message = (
                f"Order #{order.pk} created for table {order.table_number}."
            )
            messages.success(request, created_message)
            detail_url = reverse("bar:order-detail", kwargs={"pk": order.pk})
            if htmx_partial:
                response = HttpResponse(status=204)
                response["HX-Redirect"] = detail_url
                return add_htmx_toast(
                    response,
                    level="success",
                    message=created_message,
                    extra_triggers={"closeDrawer": True},
                )
            return redirect(detail_url)

    if htmx_partial:
        response = render(
            request,
            "bar/partials/drawer_form.html",
            {
                "form": form,
                "drawer_title": _("Create Order"),
                "drawer_submit_label": _("Create Order"),
                "form_action": request.path,
            },
        )
        if request.method == "POST":
            return add_htmx_toast(
                response,
                level="error",
                message=_("Please correct the form errors."),
            )
        return response

    return render(request, "bar/order_form.html", {"form": form})


class OrderDetailView(LoginRequiredMixin, generic.DetailView):
    model = Order
    template_name = "bar/order_detail.html"

    def get_queryset(self):
        return _order_detail_queryset()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            _build_order_pos_context(self.object, actor=self.request.user)
        )
        return context


@pos_action
def toggle_assign_order(request, pk):
    """Claim or release an order for the current bartender."""
    _order, outcome = toggle_assign_order_service(
        order_id=pk,
        actor=request.user,
    )
    if outcome == "taken_by_other":
        return _pos_response(
            request,
            pk,
            level="warning",
            message=_("Order has been assigned by other Bartender"),
        )
    toast_text = (
        _("Order #%(order_id)s assigned to you.") % {"order_id": pk}
        if outcome == "assigned"
        else _("Order #%(order_id)s released.") % {"order_id": pk}
    )
    return _pos_response(
        request,
        pk,
        level="success",
        message=toast_text,
        flash_message=False,
    )


@pos_action
def order_add_item(request, pk):
    """Increment or add a drink line inside a mutable order."""
    param_error = _("Invalid drink or quantity parameter.")
    drink_id = _parse_required_int(
        request.POST.get("drink_id"),
        error_message=param_error,
    )
    delta = (
            _parse_optional_int(
                request.POST.get("delta"),
                error_message=param_error,
            )
            or 1
    )
    expected_version = _parse_optional_int(
        request.POST.get("expected_version"),
        error_message=param_error,
    )

    add_order_item(
        order_id=pk,
        drink_id=drink_id,
        delta=delta,
        actor=request.user,
        expected_version=expected_version,
    )
    return _pos_response(
        request,
        pk,
        level="success",
        message=_("Order item updated."),
        flash_message=False,
    )


@pos_action
def order_set_item(request, pk, drink_id):
    """Set exact drink quantity inside a mutable order."""
    param_error = _("Invalid quantity parameter.")
    quantity = _parse_required_int(
        request.POST.get("quantity"),
        error_message=param_error,
    )
    expected_version = _parse_optional_int(
        request.POST.get("expected_version"),
        error_message=param_error,
    )

    set_order_item(
        order_id=pk,
        drink_id=drink_id,
        quantity=quantity,
        actor=request.user,
        expected_version=expected_version,
    )
    return _pos_response(
        request,
        pk,
        level="success",
        message=_("Order quantity updated."),
        flash_message=False,
    )


@pos_action
def order_remove_item(request, pk, drink_id):
    """Remove a drink line from a mutable order."""

    expected_version = _parse_optional_int(
        request.POST.get("expected_version")
    )

    remove_order_item(
        order_id=pk,
        drink_id=drink_id,
        actor=request.user,
        expected_version=expected_version,
    )
    return _pos_response(
        request,
        pk,
        level="success",
        message=_("Item removed from order."),
        flash_message=False,
    )


@pos_action
def order_pay(request, pk):
    """Close and pay an order with strict stop-list or manager override."""

    expected_version = _parse_optional_int(
        request.POST.get("expected_version")
    )
    force_override = request.POST.get("force_override") in (
        "1",
        "true",
        "True",
        "on",
    )

    override_reason = ""
    if force_override:
        if not request.user.can_force_close:
            raise PermissionDenied(
                _(
                    "Only managers and owners can force-close orders "
                    "with deficits."
                )
            )
        force_form = OrderForceCloseForm(request.POST)
        if not force_form.is_valid():
            return _render_pos_error_page(
                request,
                pk,
                level="error",
                message=_("Please provide a valid override reason."),
                status=400,
                force_close_form=force_form,
            )
        override_reason = force_form.cleaned_data["override_reason"]
        if force_form.cleaned_data.get("expected_version") is not None:
            expected_version = force_form.cleaned_data["expected_version"]

    try:
        close_and_pay_order(
            order_id=pk,
            actor=request.user,
            force_override=force_override,
            override_reason=override_reason,
            expected_version=expected_version,
            ip_address=get_client_ip(request),
        )
    except InsufficientStockError as exc:
        return _render_pos_error_page(
            request,
            pk,
            level="warning",
            message=str(exc),
            status=409,
            deficits=exc.deficits,
        )

    return _pos_response(
        request,
        pk,
        level="success",
        message=_("Order #%(order_id)s paid and stock deducted.") % {
            "order_id": pk
        },
        include_kpi_oob=True,
    )


@pos_action
def order_cancel(request, pk):
    """Cancel an unpaid order and record the cancellation in AuditLog."""

    expected_version = _parse_optional_int(
        request.POST.get("expected_version")
    )

    cancel_order(
        order_id=pk,
        actor=request.user,
        reason=request.POST.get("reason", ""),
        expected_version=expected_version,
        ip_address=get_client_ip(request),
    )
    return _pos_response(
        request,
        pk,
        level="success",
        message=_("Order #%(order_id)s cancelled.") % {"order_id": pk},
        include_kpi_oob=True,
    )
