import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from events.models import Event
from tickets.models import MessageIdempotency, Order, TicketType
from tickets.payment_check_cron import check_pending_payments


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

    def notify(self, action, status, external_reference=None, status_detail='', expires_in=timedelta(days=3),
               others=()):
        payment = {
            'id': 42, 'status': status, 'status_detail': status_detail,
            'payment_type_id': 'ticket', 'payment_method_id': 'pagofacil', 'transaction_amount': 560000,
            'date_of_expiration': (timezone.now() + expires_in).isoformat(),
            'external_reference': str(self.order.key) if external_reference is None else external_reference,
            'transaction_details': {'net_received_amount': 540000,
                                    'external_resource_url': 'https://www.mercadopago.com.ar/payments/42/ticket'},
            'barcode': {'content': '123456789'},
        }
        sdk = MagicMock()
        sdk.payment.return_value.get.return_value = {'response': payment}
        sdk.payment.return_value.search.return_value = {'response': {'results': [payment, *others]}}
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

    def test_issued_coupon_is_mailed_once(self, mint, _hmac):
        self.notify('payment.created', 'pending', status_detail='pending_waiting_payment')
        self.notify('payment.updated', 'pending', status_detail='pending_waiting_payment')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['lara@example.com'])
        message = mail.outbox[0]
        body = message.alternatives[0][0] if getattr(message, "alternatives", None) else message.body
        self.assertIn('Pago Fácil', mail.outbox[0].subject)
        self.assertIn('https://www.mercadopago.com.ar/payments/42/ticket', body)
        self.assertIn('123456789', body)

    def test_expired_coupon_cancels_order_and_mails(self, mint, _hmac):
        self.notify('payment.updated', 'cancelled', status_detail='expired', expires_in=-timedelta(minutes=5))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.CANCELLED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('venció', mail.outbox[0].subject)
        mint.assert_not_called()

    def expired_mail_body(self):
        self.notify('payment.updated', 'cancelled', status_detail='expired', expires_in=-timedelta(minutes=5))
        message = mail.outbox[-1]
        return message.alternatives[0][0] if getattr(message, 'alternatives', None) else message.body

    def test_expired_mail_offers_new_purchase_only_while_tickets_are_on_sale(self, mint, _hmac):
        self.assertNotIn('Comprar bonos', self.expired_mail_body())  # event not active, nothing on sale

        Event.objects.filter(pk=self.event.pk).update(active=True)
        TicketType.objects.create(event=self.event, name='General', price=280000, ticket_count=50)
        self.order.status = Order.OrderStatus.PENDING
        self.order.save()
        MessageIdempotency.objects.all().delete()
        self.assertIn('Comprar bonos', self.expired_mail_body())

    def test_old_expiration_cancels_without_mail(self, mint, _hmac):
        self.notify('payment.updated', 'cancelled', status_detail='expired', expires_in=-timedelta(days=20))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.CANCELLED)
        self.assertEqual(mail.outbox, [])

    def test_expired_coupon_keeps_order_with_another_live_payment(self, mint, _hmac):
        self.notify('payment.updated', 'cancelled', status_detail='expired', expires_in=-timedelta(minutes=5),
                    others=[{'id': 43, 'status': 'in_process'}])
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.PENDING)
        self.assertEqual(mail.outbox, [])

    @patch('tickets.order_cancellation.refund_payment')
    def test_payment_on_cancelled_order_is_refunded(self, refund, mint, _hmac):
        self.order.status = Order.OrderStatus.CANCELLED
        self.order.save()
        self.notify('payment.created', 'approved')
        self.notify('payment.updated', 'approved')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.OrderStatus.CANCELLED)
        mint.assert_not_called()
        refund.assert_called_with(self.order, '42', 560000, idempotency_key='mp-cancelled-order-refund:42')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('devolvimos', mail.outbox[0].subject)

    def test_created_and_updated_for_one_card_payment_mint_once(self, mint, _hmac):
        self.notify('payment.created', 'approved')
        self.notify('payment.updated', 'approved')
        mint.assert_called_once()

    def test_payment_from_another_flow_is_acknowledged(self, mint, _hmac):
        self.assertEqual(self.notify('payment.updated', 'approved', external_reference='sede-123').status_code, 200)
        self.assertEqual(self.notify('payment.updated', 'approved', external_reference='').status_code, 200)
        mint.assert_not_called()


@patch('tickets.models.mint_tickets')
class PaymentCheckCronCouponTest(TestCase):
    def setUp(self):
        now = timezone.now()
        Event.objects.filter(is_main=True).update(is_main=False)
        self.event = Event.objects.create(
            name='FA', slug='fa-cron', active=True, is_main=True,
            start=now + timedelta(days=20), end=now + timedelta(days=24),
            transfers_enabled_until=now + timedelta(days=10), header_image='events/heros/no-image.jpg',
            title='FA', description='x', max_tickets=10,
        )
        self.order = Order.objects.create(first_name='Lara', last_name='X', email='lara@example.com', phone='1',
                                          dni='1', amount=560000, event=self.event)

    def run_cron(self, merchant_payments, payment):
        response = MagicMock(status_code=200, text='')
        response.json.return_value = {'elements': [{'payments': merchant_payments}]}
        sdk = MagicMock()
        sdk.payment.return_value.get.return_value = {'response': payment}
        with patch('tickets.payment_check_cron.requests.get', return_value=response), \
                patch('mercadopago.SDK', return_value=sdk), \
                patch.dict('os.environ', {'MERCADOPAGO_ACCESS_TOKEN': 'x'}):
            check_pending_payments(None, None)
        self.order.refresh_from_db()

    def test_cron_cancels_order_with_old_expired_coupon_silently(self, mint):
        payment = {'id': 42, 'status': 'cancelled', 'status_detail': 'expired', 'payment_type_id': 'ticket',
                   'payment_method_id': 'rapipago', 'external_reference': str(self.order.key),
                   'date_of_expiration': (timezone.now() - timedelta(days=20)).isoformat()}
        self.run_cron([{'id': 42, 'status': 'cancelled', 'status_detail': 'expired'}], payment)
        self.assertEqual(self.order.status, Order.OrderStatus.CANCELLED)
        self.assertEqual(mail.outbox, [])

    def test_cron_leaves_order_with_rejected_card_alone(self, mint):
        self.run_cron([{'id': 42, 'status': 'rejected', 'status_detail': 'cc_rejected_other_reason'}], {})
        self.assertEqual(self.order.status, Order.OrderStatus.PENDING)
