from __future__ import annotations

import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.audit import alerts
from apps.core import ratelimit
from apps.core.client_ip import client_ip
from apps.core.exceptions import DomainError, PermissionFailure, ValidationFailure

from . import services

logger = logging.getLogger("ba.billing")

# Real payment events are a few kilobytes. Anything bigger is refused before it is read or
# its signature computed, so a flood of large fakes can't tie up memory and CPU.
MAX_BODY_BYTES = 64 * 1024
# After this many bad signatures in an hour, a network address is refused without checking.
# Genuine provider events are signed correctly, so they never count towards it.
BAD_SIGNATURES_PER_HOUR = 20


def _refuse_early(request):
    """A response refusing the request before any work is done, or None to carry on."""
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY_BYTES:
        return JsonResponse({"detail": "Payload too large."}, status=413)
    if ratelimit.used("webhook-bad-signature", client_ip(request) or "-") >= BAD_SIGNATURES_PER_HOUR:
        return JsonResponse({"detail": "Too many invalid requests."}, status=429)
    if len(request.body) > MAX_BODY_BYTES:  # no or wrong Content-Length
        return JsonResponse({"detail": "Payload too large."}, status=413)
    return None


def _bad_signature(request) -> None:
    ratelimit.hit("webhook-bad-signature", client_ip(request) or "-",
                  limit=BAD_SIGNATURES_PER_HOUR, window_seconds=3600)


# CSRF exempt on purpose: Paystack's and Flutterwave's servers call these, not a browser, and
# can't send a CSRF token. They are authenticated by signature and the provider's own record.
@csrf_exempt
@require_POST
def paystack_webhook(request):
    """Signature-verified, idempotent provider callback.

    The browser return page never marks a task paid; only this endpoint and
    finance verification can release work.
    """
    refused = _refuse_early(request)
    if refused is not None:
        return refused
    signature = request.headers.get("X-Paystack-Signature", "")
    try:
        event, duplicate = services.process_webhook(
            raw_body=request.body, signature=signature
        )
    except PermissionFailure:
        _bad_signature(request)
        logger.warning("Rejected paystack webhook with an invalid signature")
        alerts.count("billing.webhook_bad_signature", "paystack", {"provider": "Paystack"})
        return JsonResponse({"detail": "Invalid signature."}, status=401)
    except ValidationFailure as exc:
        logger.warning("Rejected malformed paystack webhook: %s", exc.message)
        return JsonResponse({"detail": "Malformed payload."}, status=400)
    except services.PaymentProviderUnavailable:
        # Nothing was stored; Paystack retries the event later.
        logger.warning("Paystack verify call failed; asking Paystack to retry the webhook")
        return JsonResponse({"detail": "Try again later."}, status=503)
    except RuntimeError:
        logger.error("Paystack webhook received while payments are disabled")
        return JsonResponse({"detail": "Payments are not enabled."}, status=503)
    except DomainError:
        return JsonResponse({"detail": "Webhook rejected."}, status=400)

    return JsonResponse(
        {
            "status": "ok",
            "duplicate": duplicate,
            "outcome": event.outcome or "pending",
        }
    )


@csrf_exempt
@require_POST
def flutterwave_webhook(request):
    """Flutterwave's callback for US dollar payments. Same rules as Paystack's:
    the secret hash must match, each event is stored once, and Flutterwave's own
    verify answer must agree with our record before anything is marked paid."""
    refused = _refuse_early(request)
    if refused is not None:
        return refused
    signature = request.headers.get("verif-hash", "")
    try:
        event, duplicate = services.process_webhook(
            raw_body=request.body, signature=signature, provider="flutterwave"
        )
    except PermissionFailure:
        _bad_signature(request)
        logger.warning("Rejected flutterwave webhook with an invalid hash")
        alerts.count("billing.webhook_bad_signature", "flutterwave", {"provider": "Flutterwave"})
        return JsonResponse({"detail": "Invalid signature."}, status=401)
    except ValidationFailure as exc:
        logger.warning("Rejected malformed flutterwave webhook: %s", exc.message)
        return JsonResponse({"detail": "Malformed payload."}, status=400)
    except services.PaymentProviderUnavailable:
        logger.warning("Flutterwave verify call failed; asking Flutterwave to retry the webhook")
        return JsonResponse({"detail": "Try again later."}, status=503)
    except RuntimeError:
        logger.error("Flutterwave webhook received while payments are disabled")
        return JsonResponse({"detail": "Payments are not enabled."}, status=503)
    except DomainError:
        return JsonResponse({"detail": "Webhook rejected."}, status=400)
    return JsonResponse({"status": "ok", "duplicate": duplicate, "outcome": event.outcome or "pending"})
