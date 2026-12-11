"""Cash coupons (Pago Fácil, Rapipago): MercadoPago creates the payment pending when the buyer
prints the coupon, approves it when it is paid at the counter, or cancels it with status_detail
'expired' after its date_of_expiration. We mail the coupon when it is issued, and when it expires
unpaid we cancel the order and say so."""
import hashlib
import logging
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tickets.models import MessageIdempotency, Order, TicketType
from utils.email import send_mail

logger = logging.getLogger(__name__)

COUPON_PAYMENT_TYPES = ('ticket', 'atm')
# A payment in one of these states may still pay the order, so an expired coupon does not cancel it.
LIVE_PAYMENT_STATUSES = ('approved', 'authorized', 'pending', 'in_process', 'in_mediation')
# Orders an approved payment is acted on: pending ones are confirmed, cancelled ones refunded
# (a coupon-expired order's MP checkout link still takes payments).
PAYABLE_STATUSES = (Order.OrderStatus.PENDING, Order.OrderStatus.CANCELLED)
# Expirations found later than this (old orders cleaned up by the cron) cancel without a mail.
EXPIRED_MAIL_WINDOW = timedelta(days=2)

PAYMENT_METHOD_NAMES = {'pagofacil': 'Pago Fácil', 'rapipago': 'Rapipago'}


def find_order(external_reference):
    """The order an MP payment belongs to, or None for payments of other flows (sede, caja)."""
    if not external_reference:
        return None
    try:
        return Order.objects.filter(key=external_reference).first()
    except ValidationError:
        return None


def is_coupon(payment):
    return payment.get('payment_type_id') in COUPON_PAYMENT_TYPES


def is_expired_coupon(payment):
    return is_coupon(payment) and payment.get('status') == 'cancelled' and payment.get('status_detail') == 'expired'


def _expiration(payment):
    value = payment.get('date_of_expiration')
    return parse_datetime(value) if value else None


def event_has_tickets_on_sale(event):
    """Whether the buyer could buy again right now: the same ticket types the checkout offers."""
    if event is None or not event.active or (event.tickets_remaining() or 0) <= 0:
        return False
    return (TicketType.objects.get_available_ticket_types_for_current_events()
            .filter(event=event, do_not_show_in_checkout=False).exists())


def _send_once(key, order, **mail_kwargs):
    """Send a mail at most once per key, even if MP repeats the notification."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    _, created = MessageIdempotency.objects.get_or_create(
        hash=digest, defaults={'email': order.email, 'payload': {'key': key, 'order': order.id}},
    )
    if created:
        send_mail(recipient_list=[order.email], **mail_kwargs)


def coupon_issued(order, payment):
    """Mail the buyer their coupon and the date it must be paid by."""
    expiration = _expiration(payment)
    if order.status != Order.OrderStatus.PENDING or (expiration and expiration < timezone.now()):
        return
    _send_once(
        f"mp-coupon-issued:{payment['id']}", order,
        template_name='coupon_issued',
        context={
            'order': order,
            'event': order.event,
            'method': PAYMENT_METHOD_NAMES.get(payment.get('payment_method_id'), 'efectivo'),
            'amount': payment.get('transaction_amount'),
            'expiration': expiration,
            'coupon_url': (payment.get('transaction_details') or {}).get('external_resource_url'),
            'barcode': (payment.get('barcode') or {}).get('content'),
        },
    )
    logger.info(f"Coupon {payment['id']} mailed for order {order.key}")


def coupon_expired(order, payment, other_payments):
    """Cancel the order when its coupon expired unpaid and no other payment can still pay it.
    other_payments: the order's MP payments, each with at least id and status."""
    if any(p.get('status') in LIVE_PAYMENT_STATUSES and str(p.get('id')) != str(payment['id'])
           for p in other_payments):
        logger.info(f"Coupon {payment['id']} expired but order {order.key} has another live payment")
        return False

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status != Order.OrderStatus.PENDING:
            return False
        order.status = Order.OrderStatus.CANCELLED
        order.save()
    logger.info(f"Order {order.key} cancelled: coupon {payment['id']} expired")

    expiration = _expiration(payment)
    if expiration and timezone.now() - expiration <= EXPIRED_MAIL_WINDOW:
        _send_once(
            f"mp-coupon-expired:{payment['id']}", order,
            template_name='coupon_expired',
            context={
                'order': order,
                'event': order.event,
                'method': PAYMENT_METHOD_NAMES.get(payment.get('payment_method_id'), 'efectivo'),
                'expiration': expiration,
                'can_buy_again': event_has_tickets_on_sale(order.event),
            },
        )
    return True


def refund_payment_on_cancelled_order(order, payment):
    """Money came in for an order already cancelled (its coupon expired, then the buyer paid the
    same MP checkout link another way): refund it in full, keep the order cancelled, tell the buyer."""
    from tickets.order_cancellation import refund_payment

    payment_id = str(payment['id'])
    amount = payment.get('transaction_amount') or 0
    refund_payment(order, payment_id, amount, idempotency_key=f'mp-cancelled-order-refund:{payment_id}')
    logger.warning(f"Order {order.key} was cancelled; refunded payment {payment_id} of ${amount}")
    _send_once(
        f"mp-cancelled-order-refund:{payment_id}", order,
        template_name='cancelled_order_refunded',
        context={'order': order, 'event': order.event, 'amount': amount,
                 'can_buy_again': event_has_tickets_on_sale(order.event)},
    )
