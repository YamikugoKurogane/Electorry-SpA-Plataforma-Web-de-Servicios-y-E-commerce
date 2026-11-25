from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

REGISTRO = {
    "sandbox": "apps.pagos.gateways.sandbox.SandboxGateway",
    "webpay": "apps.pagos.gateways.webpay.WebpayGateway",
    "mercadopago": "apps.pagos.gateways.mercadopago.MercadoPagoGateway",
}

# Texto que ve el cliente al elegir cómo pagar.
ETIQUETAS = {
    "webpay": "Webpay (tarjetas de crédito, débito y prepago)",
    "mercadopago": "Mercado Pago",
    "sandbox": "Pago simulado (solo pruebas)",
}


def obtener_pasarela(nombre=None):
    nombre = nombre or settings.PAYMENT_GATEWAY
    ruta = REGISTRO.get(nombre)
    if not ruta:
        raise ImproperlyConfigured(f"Pasarela de pago desconocida: {nombre}")
    if nombre == "sandbox" and not settings.PAYMENT_SANDBOX_PERMITIDO:
        raise ImproperlyConfigured("La pasarela sandbox no está permitida en este entorno.")
    return import_string(ruta)()


def pasarelas_habilitadas():
    """Medios de pago que se ofrecen en el checkout: [(nombre, etiqueta), ...] (ver PAYMENT_GATEWAYS)."""
    return [
        (nombre, ETIQUETAS.get(nombre, nombre))
        for nombre in settings.PAYMENT_GATEWAYS
        if nombre in REGISTRO and (nombre != "sandbox" or settings.PAYMENT_SANDBOX_PERMITIDO)
    ]
