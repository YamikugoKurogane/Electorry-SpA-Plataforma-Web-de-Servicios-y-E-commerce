"""Adaptador Mercado Pago Checkout Pro (Chile, CLP).

Flujo:
1. `iniciar` crea una *preferencia* y redirige al cliente a su `init_point`.
2. El cliente paga en Mercado Pago y vuelve a las `back_urls`; esa vuelta solo sirve para mostrarle el resultado.
3. Mercado Pago avisa por webhook (servidor a servidor, firmado con HMAC). Es la confirmación confiable: el cliente
   puede cerrar la pestaña antes de volver al sitio.

El «token» del pago es el `external_reference` de la preferencia (orden + sufijo aleatorio, no adivinable). Nada de lo
que llega por la URL se da por cierto: el estado y el monto se consultan siempre a la API con el Access Token del
comercio. No se guardan datos de tarjeta (RNF-SEG-06).
"""
import hashlib
import hmac
import json
import logging
import secrets
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from .base import InicioPago, OrdenPago, PasarelaError, PasarelaPago, ResultadoPago

log = logging.getLogger("electorry.pagos")

API_URL = "https://api.mercadopago.com"
ESTADOS_PENDIENTES = {"pending", "in_process", "authorized", "in_mediation"}
# Solo campos no sensibles (sin tarjeta ni datos del pagador).
CAMPOS_DETALLE = ("id", "status", "status_detail", "payment_method_id", "payment_type_id", "installments", "transaction_amount")


def _entero(valor):
    try:
        return int(round(float(valor)))
    except (TypeError, ValueError):
        return None


class MercadoPagoGateway(PasarelaPago):
    nombre = "mercadopago"
    reabrir_rechazados = True  # tras un rechazo el cliente puede reintentar con otro medio en la misma preferencia

    def _llamar(self, metodo, ruta, cuerpo=None, parametros=None):
        token = settings.MERCADOPAGO_ACCESS_TOKEN
        if not token:
            raise PasarelaError("Mercado Pago no está configurado (falta MERCADOPAGO_ACCESS_TOKEN).")
        url = API_URL + ruta + (f"?{urllib.parse.urlencode(parametros)}" if parametros else "")
        datos = json.dumps(cuerpo).encode() if cuerpo is not None else None
        req = urllib.request.Request(
            url, data=datos, method=metodo,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=settings.PAYMENT_TIMEOUT) as resp:  # noqa: S310
                return json.loads(resp.read().decode() or "{}")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            raise PasarelaError(f"Mercado Pago no respondió correctamente: {exc}") from exc

    def iniciar(self, orden: OrdenPago, url_retorno: str) -> InicioPago:
        referencia = f"{orden.orden_compra}-{secrets.token_hex(8)}"
        preferencia = {
            "items": [{
                "title": f"Compra en {settings.EMPRESA['nombre']}", "quantity": 1,
                "unit_price": orden.monto, "currency_id": "CLP",
            }],
            "external_reference": referencia,
            "back_urls": {"success": url_retorno, "failure": url_retorno, "pending": url_retorno},
        }
        if url_retorno.startswith("https://"):
            # El regreso automático y el webhook necesitan una dirección pública con HTTPS; en desarrollo local
            # (http://localhost) se omiten y el cliente vuelve con el botón «Volver al sitio» de Mercado Pago.
            preferencia["auto_return"] = "approved"
            preferencia["notification_url"] = self._url_webhook(url_retorno)
        resp = self._llamar("POST", "/checkout/preferences", preferencia)
        if not resp.get("init_point"):
            raise PasarelaError("Respuesta inesperada de Mercado Pago al crear la preferencia.")
        return InicioPago(token=referencia, url=resp["init_point"], metodo="GET")

    def confirmar(self, token: str) -> ResultadoPago:
        """`token` = external_reference. Consulta los pagos de esa orden y decide con el más favorable."""
        resp = self._llamar(
            "GET", "/v1/payments/search",
            parametros={"external_reference": token, "sort": "date_created", "criteria": "desc"},
        )
        pagos = [p for p in resp.get("results", []) if p.get("external_reference") == token]
        aprobado = next((p for p in pagos if p.get("status") == "approved"), None)
        if aprobado:
            return ResultadoPago(
                aprobado=True, referencia=str(aprobado.get("id", "")), detalle=self._detalle(aprobado),
                monto=_entero(aprobado.get("transaction_amount")),
            )
        en_curso = next((p for p in pagos if p.get("status") in ESTADOS_PENDIENTES), None)
        if en_curso or not pagos:  # sin pagos aún: el cliente no ha terminado (o abandonó) y puede volver a pagar
            ref = str(en_curso.get("id", "")) if en_curso else ""
            return ResultadoPago(
                aprobado=False, pendiente=True, referencia=ref,
                detalle=self._detalle(en_curso) if en_curso else {"status": "sin_pagos"},
            )
        return ResultadoPago(aprobado=False, referencia=str(pagos[0].get("id", "")), detalle=self._detalle(pagos[0]))

    def token_desde_request(self, request):
        referencia = request.GET.get("external_reference", "")
        # Mercado Pago escribe «null» si el cliente vuelve sin haber pagado. Nunca se marca «anulado» desde la URL:
        # el estado real se consulta a la API (ver `confirmar`).
        return ("" if referencia in ("", "null") else referencia), False

    # ------------------------------------------------------------------ webhook
    def token_desde_webhook(self, request):
        """Valida la firma del aviso y devuelve el token del pago notificado (None si el evento no aplica).

        Lanza PermissionDenied si la firma no es válida y PasarelaError si no se puede consultar a Mercado Pago.
        """
        data_id = request.GET.get("data.id", "")
        self._validar_firma(request, data_id)
        if request.GET.get("type") != "payment" or not data_id.isdigit():  # isdigit: el id va dentro de la URL de la API
            return None
        return self._llamar("GET", f"/v1/payments/{data_id}").get("external_reference") or None

    @staticmethod
    def _validar_firma(request, data_id):
        secreto = settings.MERCADOPAGO_WEBHOOK_SECRET
        if not secreto:
            log.error("Webhook de Mercado Pago rechazado: falta MERCADOPAGO_WEBHOOK_SECRET.")
            raise PermissionDenied("Webhook sin secreto configurado.")
        partes = {}
        for trozo in request.headers.get("x-signature", "").split(","):
            if "=" in trozo:
                clave, valor = trozo.split("=", 1)
                partes[clave.strip()] = valor.strip()
        ts, recibida = partes.get("ts", ""), partes.get("v1", "")
        request_id = request.headers.get("x-request-id", "")
        # Plantilla de Mercado Pago: id:[data.id];request-id:[x-request-id];ts:[ts]; (se omiten los valores ausentes)
        manifiesto = (f"id:{data_id.lower()};" if data_id else "") + (f"request-id:{request_id};" if request_id else "") + (f"ts:{ts};" if ts else "")
        esperada = hmac.new(secreto.encode(), manifiesto.encode(), hashlib.sha256).hexdigest()
        if not (ts and recibida and hmac.compare_digest(esperada, recibida)):
            raise PermissionDenied("Firma de webhook inválida.")

    # ------------------------------------------------------------------ utilidades
    @staticmethod
    def _url_webhook(url_retorno):
        partes = urllib.parse.urlsplit(url_retorno)
        return f"{partes.scheme}://{partes.netloc}" + reverse("pagos:webhook", kwargs={"proveedor": "mercadopago"})

    @staticmethod
    def _detalle(pago):
        return {k: pago.get(k) for k in CAMPOS_DETALLE if k in pago}
