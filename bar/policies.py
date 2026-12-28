from bar.models import Order, Staff


FINAL_ORDER_STATUSES = frozenset({
    Order.Status.PAID,
    Order.Status.CANCELLED,
})


def is_order_mutable(order: Order) -> bool:
    """Return True if an order can still be edited, paid, or cancelled."""
    return order.status not in FINAL_ORDER_STATUSES

def can_modify_order_items(
        actor: Staff | None,
        order: Order,
) -> bool:
    """Return True if actor can edit items on a mutable order."""
    if not is_order_mutable(order):
        return False
    if actor is None:
        return True
    return actor.can_manage_bar or order.bartender_id in (None, actor.pk)

def can_cancel_order(actor: Staff, order: Order) -> bool:
    """Return True if actor can cancel a mutable order."""
    return can_modify_order_items(actor, order)

def can_pay_order(actor: Staff | None, order: Order) -> bool:
    """Return True if actor can pay and close a mutable order."""
    if not is_order_mutable(order):
        return False
    if actor is None:
        return True
    return actor.can_manage_bar or order.bartender_id == actor.pk

def can_force_close(actor: Staff | None) -> bool:
    """Return True if actor can force-close orders with stock deficits."""
    return bool(actor and actor.can_force_close)
