import hashlib
import hmac
import json
import logging
import urllib

import mercadopago
from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from tickets.models import Order, OrderTicket
from tickets.mp_coupons import (
    PAYABLE_STATUSES, coupon_expired, coupon_issued, find_order, is_coupon, is_expired_coupon,
    refund_payment_on_cancelled_order,
)

PAYMENT_ACTIONS = ('payment.created', 'payment.updated')


@csrf_exempt
def mercadopago_webhook(request):
    if request.method == 'POST':
        try:
            if not verify_hmac_request(request):
                logging.info("HMAC verification failed")
                return JsonResponse({"status": "forbidden"}, status=403)

            payload = json.loads(request.body)
            logging.info("Webhook payload:")
            logging.info(payload)

            # Cash coupons (Pago Fácil, Rapipago) and payments under review are created as
            # pending and approved later, which MercadoPago reports as payment.updated.
            if payload.get('action') in PAYMENT_ACTIONS:
                handle_payment_notification(payload)

            return JsonResponse({"status": "success"}, status=200)

        except AttributeError as e:
            logging.error(f"Attribute error: {str(e)}")
            return JsonResponse({"status": "error", "message": "Internal attribute error"}, status=500)

        except KeyError as e:
            logging.error(f"Key error: {str(e)}")
            return JsonResponse({"status": "error", "message": f"Missing key: {str(e)}"}, status=400)

        except Exception as e:
            logging.error(f"Unexpected error: {str(e)}")
            return JsonResponse({"status": "error", "message": "An unexpected error occurred"}, status=500)
    else:
        return JsonResponse({"status": "method not allowed"}, status=405)


def verify_hmac_request(request):
    try:
        x_signature = request.headers.get("x-signature")
        x_request_id = request.headers.get("x-request-id")
        query_params = urllib.parse.parse_qs(request.GET.urlencode())
        data_id = query_params.get("data.id", [""])[0]

        ts, hash_value = parse_signature(x_signature)

        if verify_hmac(data_id, x_request_id, ts, hash_value):
            logging.info("HMAC verification passed")
            return True
        return False

    except Exception as e:
        logging.error(f"Error during HMAC verification: {str(e)}")
        raise e


def parse_signature(x_signature):
    ts = None
    hash_value = None
    parts = x_signature.split(",")

    for part in parts:
        key_value = part.split("=", 1)
        if len(key_value) == 2:
            key = key_value[0].strip()
            value = key_value[1].strip()
            if key == "ts":
                ts = value
            elif key == "v1":
                hash_value = value

    return ts, hash_value


def verify_hmac(data_id, x_request_id, ts, hash_value):
    secret = settings.MERCADOPAGO['WEBHOOK_SECRET']
    manifest = f"id:{data_id};request-id:{x_request_id};ts:{ts};"
    hmac_obj = hmac.new(secret.encode(), msg=manifest.encode(), digestmod=hashlib.sha256)
    sha = hmac_obj.hexdigest()
    return sha == hash_value


def handle_payment_notification(payload):
    try:
        sdk = mercadopago.SDK(settings.MERCADOPAGO['ACCESS_TOKEN'])
        payment = sdk.payment().get(payload['data']['id'])['response']
        logging.info(payment)

        order = find_order(payment.get('external_reference'))
        if order is None:
            # Payments from other flows (sede, caja) share the account; not ours to handle.
            logging.info(f"No order for external_reference {payment.get('external_reference')}")
            return

        if payment['status'] == 'approved':
            order_approved(order, payment)
        elif is_coupon(payment) and payment['status'] == 'pending':
            coupon_issued(order, payment)
        elif is_expired_coupon(payment):
            others = sdk.payment().search({'external_reference': str(order.key)})['response'].get('results', [])
            coupon_expired(order, payment, others)

    except KeyError as e:
        logging.error(f"Missing key in payload: {str(e)}")
        raise e

    except Exception as e:
        logging.error(f"Error handling payment notification: {str(e)}")
        raise e


def order_approved(order, payment):
    # payment.created and payment.updated for one card payment arrive together, and the
    # payment check cron races both: lock the row so the tickets are minted only once.
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status not in PAYABLE_STATUSES:
            logging.info(f"Order {order.key} already confirmed")
            return
        if order.status == Order.OrderStatus.CANCELLED:
            refund_payment_on_cancelled_order(order, payment)
            return

        order.status = Order.OrderStatus.PROCESSING
        order.processor_callback = payment
        order.net_received_amount = payment.get('transaction_details', {}).get('net_received_amount')
        order.save()
