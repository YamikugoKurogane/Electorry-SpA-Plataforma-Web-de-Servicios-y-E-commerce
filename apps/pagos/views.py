from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from apps.core.permisos import SOLO_CLIENTE, rol_requerido
from apps.tienda.models import Venta

from . import services
from .gateways import obtener_pasarela, pasarelas_habilitadas
from .gateways.base import PasarelaError
from .gateways.sandbox import SandboxGateway
from .models import EstadoPago


def _url_publica(request, nombre_url, **kwargs):
    """URL absoluta que verá el proveedor. Detrás de un túnel (ngrok) se fija con PAYMENT_PUBLIC_BASE_URL."""
    ruta = reverse(nombre_url, kwargs=kwargs)
    base = settings.PAYMENT_PUBLIC_BASE_URL.rstrip("/")
    return f"{base}{ruta}" if base else request.build_absolute_uri(ruta)


def _pasarela_o_404(nombre=None):
    try:
        return obtener_pasarela(nombre)
    except ImproperlyConfigured:
        raise Http404("Medio de pago desconocido.")


@rol_requerido(*SOLO_CLIENTE)
@require_http_methods(["GET", "POST"])
def iniciar(request, venta_id):
    """Inicia (o reintenta) el pago con el medio que elija el cliente. Solo el dueño de la venta (S1)."""
    venta = get_object_or_404(Venta, pk=venta_id, cliente=request.user)
    if not venta.pagable:
        messages.info(request, "Esta compra ya no admite pago.")
        return redirect("tienda:compra", pk=venta.pk)
    opciones = pasarelas_habilitadas()
    if request.method == "GET":
        return render(request, "pagos/confirmar.html", {"venta": venta, "opciones": opciones})
    elegido = request.POST.get("proveedor") or (opciones[0][0] if len(opciones) == 1 else "")
    if elegido not in {nombre for nombre, _ in opciones}:  # solo medios habilitados: el valor viene del navegador
        messages.error(request, "Elige un medio de pago para continuar.")
        return redirect("pagos:iniciar", venta_id=venta.pk)
    pago, inicio = services.iniciar_pago(
        venta, _url_publica(request, "pagos:retorno_proveedor", proveedor=elegido), pasarela=obtener_pasarela(elegido)
    )
    if inicio is None:
        messages.error(
            request,
            "No pudimos conectar con el medio de pago en este momento. Tu compra quedó guardada como pendiente de pago; puedes reintentar en unos minutos.",
        )
        return redirect("tienda:compra", pk=venta.pk)
    if inicio.metodo == "POST":
        return render(request, "pagos/redirigir.html", {"inicio": inicio})
    return redirect(inicio.url)


@csrf_exempt  # Webpay retorna con POST desde otro dominio; se valida con el token del proveedor.
@require_http_methods(["GET", "POST"])
def retorno(request, proveedor=None):
    """Regreso del cliente. `proveedor` identifica la pasarela; sin él se usa la predeterminada (enlaces antiguos)."""
    pasarela = _pasarela_o_404(proveedor)
    token, cancelado = pasarela.token_desde_request(request)
    if not token:
        messages.error(request, "No recibimos información del pago.")
        return redirect("tienda:mis_compras")
    pago = services.confirmar_pago(token, pasarela=pasarela, cancelado=cancelado, request=request)
    if pago is None:
        raise Http404("Pago no encontrado.")
    venta = pago.venta
    if pago.estado == EstadoPago.APROBADO:
        messages.success(request, f"¡Pago exitoso! Tu compra {venta.codigo} está confirmada.")
    elif pago.estado == EstadoPago.RECHAZADO:
        messages.error(request, "El pago fue rechazado o anulado. Tu compra sigue pendiente: puedes reintentar el pago.")
    elif pago.detalle.get("error"):
        messages.warning(request, "No pudimos confirmar el pago todavía. Si ya fue cobrado, no se perderá tu pedido; reintenta en unos minutos o contáctanos.")
    else:
        messages.info(
            request,
            "Aún no recibimos la confirmación de tu pago. Si ya pagaste, te avisaremos por correo apenas se acredite; "
            "si no alcanzaste a completarlo, puedes reintentarlo desde tu compra.",
        )
    if request.user.is_authenticated and venta.cliente_id == request.user.pk:
        return redirect("tienda:compra", pk=venta.pk)
    return redirect("core:inicio")


@csrf_exempt  # Lo llama el proveedor (servidor a servidor, sin cookies): se autentica con la firma del aviso.
@require_POST
def webhook(request, proveedor):
    """Aviso de pago del proveedor (Mercado Pago). Confirma el pago de forma idempotente, aunque el cliente no vuelva."""
    pasarela = _pasarela_o_404(proveedor)
    if not hasattr(pasarela, "token_desde_webhook"):
        raise Http404("Este medio de pago no usa webhook.")
    try:
        token = pasarela.token_desde_webhook(request)
    except PermissionDenied:
        return HttpResponse(status=401)
    except PasarelaError:
        return HttpResponse(status=503)  # el proveedor reintenta si no recibe 200
    if token:
        pago = services.confirmar_pago(token, pasarela=pasarela, request=request)
        if pago is not None and pago.detalle.get("error"):  # no se pudo consultar al proveedor: que reintente
            return HttpResponse(status=503)
    return HttpResponse(status=200)


@rol_requerido(*SOLO_CLIENTE)
def sandbox(request, token):
    """Pantalla simulada de la pasarela (solo disponible con el sandbox habilitado)."""
    try:
        obtener_pasarela("sandbox")
    except Exception:
        raise Http404
    if not SandboxGateway.existe(token):
        raise Http404
    if request.method == "POST":
        SandboxGateway.resolver(token, request.POST.get("resultado") == "aprobar")
        return redirect(f"{reverse('pagos:retorno_proveedor', kwargs={'proveedor': 'sandbox'})}?token_ws={token}")
    return render(request, "pagos/sandbox.html", {"token": token})
