import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from events.models import Event
from tickets.models import Order


@patch('tickets.views.webhooks.verify_hmac_request', return_value=True)
@patch('tickets.models.mint_tickets')
class MercadoPagoWebhookTest(TestCase):
    """Orders are confirmed from payment.created and payment.updated alike: cash coupons
    (Pago Fácil, Rapipago) are created pending and only approved by a later update."""

    def setUp(self):
        now = timezone.now()
        self.event = Event.objects.create(
            name='FA', slug='fa-mp', start=now + timedelta(days=20), end=now + timedelta(days=24),
            transfers_enabled_until=now + timedelta(days=10), header_image='events/heros/no-image.jpg',
            title='FA', description='x', max_tickets=10,
        )
        self.order = Order.objects.create(first_name='Lara', last_name='X', email='lara@example.com', phone='1',
                                          dni='1', amount=560000, event=self.event)

    def notify(self, action, status, external_reference=None):
        payment = {
            'id': 42, 'status': status, 'payment_method_id': 'pagofacil',
            'external_reference': str(self.order.key) if external_reference is None else external_reference,
            'transaction_details': {'net_received_amount': 540000},
        }
        sdk = MagicMock()
        sdk.payment.return_value.get.return_value = {'response': payment}
        with patch('tickets.views.webhooks.mercadopago.SDK', return_value=sdk):
            return self.client.post(
                reverse('mercadopago_webhook') + '?data.id=42',
                data=json.dumps({'action': action, 'type': 'payment', 'data': {'id': '42'}}),
                content_type='application/json',
            )

    def test_coupon_paid_later_confirms_order_on_update(self, mint, _hmac):
        self.assertEqual(self.notify('payment.created', 'pending').status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.PENDING)

        self.assertEqual(self.notify('payment.updated', 'approved').status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.PROCESSING)
        self.assertEqual(self.order.net_received_amount, 540000)
        mint.assert_called_once()

    def test_expired_coupon_leaves_order_pending(self, mint, _hmac):
        self.notify('payment.updated', 'cancelled')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.PENDING)
        mint.assert_not_called()

    def test_created_and_updated_for_one_card_payment_mint_once(self, mint, _hmac):
        self.notify('payment.created', 'approved')
        self.notify('payment.updated', 'approved')
        mint.assert_called_once()

    def test_payment_from_another_flow_is_acknowledged(self, mint, _hmac):
        self.assertEqual(self.notify('payment.updated', 'approved', external_reference='sede-123').status_code, 200)
        self.assertEqual(self.notify('payment.updated', 'approved', external_reference='').status_code, 200)
        mint.assert_not_called()
