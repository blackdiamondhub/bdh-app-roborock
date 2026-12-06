import json
import logging

from bdh_sdk import ADMIN, GUEST
from bdh_sdk.auth import is_admin
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from . import service

log = logging.getLogger(__name__)


def _mode(request):
    return ADMIN if is_admin(request) else GUEST


@require_GET
def index(request):
    return render(request, "roborock/index.html")


@require_GET
def state(request):
    try:
        return JsonResponse({**service.snapshot(), "can_control": service.can_control(_mode(request))})
    except service.AppError as exc:
        log.warning("Device status unavailable: %s", exc)
        return JsonResponse({"error": str(exc)}, status=503)


@require_POST
def control(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON."}, status=400)
    if not isinstance(data, dict) or set(data) != {"enabled"}:
        return JsonResponse({"error": "Supply only enabled: true or false."}, status=400)
    try:
        current = service.set_enabled(data["enabled"], _mode(request))
    except service.PermissionDenied as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    except service.AppError as exc:
        log.warning("Device action refused: %s", exc)
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({**current, "can_control": service.can_control(_mode(request))})
