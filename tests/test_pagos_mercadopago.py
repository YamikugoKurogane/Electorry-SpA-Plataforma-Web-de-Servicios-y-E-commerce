"""Mercado Pago (Checkout Pro) + elección de medio de pago + webhook.

Nunca se llama a la red: `MercadoPagoGateway._llamar` se reemplaza por un doble (`FakeMP`).
"""
import hashlib
import hmac
import urllib.error
from unittest import mock
from urllib.parse import quote

from django.test import Client, override_settings
from django.urls import reverse

from apps.pagos import services as pagos
from apps.pagos.gateways import obtener_pasarela, pasarelas_habilitadas
from apps.pagos.gateways.base import OrdenPago, PasarelaError
from apps.pagos.gateways.mercadopago import MercadoPagoGateway
from apps.pagos.gateways.webpay import RUTA as RUTA_WEBPAY, WebpayGateway
from apps.pagos.models import EstadoPago, Pago
from apps.tienda import services as ventas
from apps.tienda.models import EstadoVenta

from .base import BaseTest

ENTREGA = {"nombre_cliente": "Carla", "direccion_entrega": "Calle 1", "telefono_contacto": "+56911111111"}
SECRETO = "secreto-webhook"
HTTPS = "https://electorry.cl/pagos/retorno/mercadopago/"
INIT_POINT = "https://www.mercadopago.cl/checkout/v1/redirect?pref_id=pref-1"
APROBADO = {"id": 555, "status": "approved", "transaction_amount": 7000, "currency_id": "CLP", "payment_method_id": "visa", "installments": 1}


class FakeMP:
    """Doble de `MercadoPagoGateway._llamar`: responde según la ruta y guarda las llamadas."""

    def __init__(self, pagos=(), referencia_webhook=None):
        self.pagos = list(pagos)
        self.referencia_webhook = referencia_webhook
        self.llamadas = []
        self.falla_busqueda = False

    def __call__(self, gateway, metodo, ruta, cuerpo=None, parametros=None):
        self.llamadas.append((metodo, ruta, cuerpo, parametros))
        if ruta == "/checkout/preferences":
            return {"id": "pref-1", "init_point": INIT_POINT}
        if ruta == "/v1/payments/search":
            if self.falla_busqueda:
                raise PasarelaError("caída")
            ref = parametros["external_reference"]
            return {"results": [{"external_reference": ref, **p} for p in self.pagos]}
        if ruta.startswith("/v1/payments/"):
            return {"id": ruta.rsplit("/", 1)[-1], "external_reference": self.referencia_webhook}
        raise AssertionError(f"ruta inesperada: {ruta}")

    def rutas(self):
        return [ruta for _, ruta, _, _ in self.llamadas]


def firmar(data_id, request_id="req-1", ts="1700000000", secreto=SECRETO):
    manifiesto = f"id:{data_id};request-id:{request_id};ts:{ts};"
    return hmac.new(secreto.encode(), manifiesto.encode(), hashlib.sha256).hexdigest()


@override_settings(
    MERCADOPAGO_ACCESS_TOKEN="token-de-prueba", MERCADOPAGO_WEBHOOK_SECRET=SECRETO,
    PAYMENT_GATEWAYS=["webpay", "mercadopago"], PAYMENT_PUBLIC_BASE_URL="",
)
class BaseMP(BaseTest):
    def setUp(self):
        self.venta = ventas.crear_venta(cliente=self.cliente, lineas=[{"producto": self.producto, "cantidad": 1}], datos_entrega=ENTREGA)
        self.gw = MercadoPagoGateway()

    def iniciar_mp(self, fake, url=HTTPS):
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            pago, inicio = pagos.iniciar_pago(self.venta, url, pasarela=self.gw)
        return pago, inicio

    def confirmar_mp(self, fake, token):
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            return pagos.confirmar_pago(token, pasarela=self.gw)


class AdaptadorMercadoPagoTests(BaseMP):
    def test_iniciar_crea_preferencia_con_referencia_propia_y_urls(self):
        fake = FakeMP()
        pago, inicio = self.iniciar_mp(fake)
        _, ruta, cuerpo, _ = fake.llamadas[0]
        self.assertEqual(ruta, "/checkout/preferences")
        self.assertEqual(inicio.url, INIT_POINT)
        self.assertEqual(inicio.metodo, "GET")
        self.assertTrue(inicio.token.startswith(f"V{self.venta.pk}-P{pago.pk}-"))
        self.assertEqual(cuerpo["external_reference"], inicio.token)
        self.assertEqual(cuerpo["items"][0]["unit_price"], 7000)
        self.assertEqual(cuerpo["items"][0]["currency_id"], "CLP")
        self.assertEqual(cuerpo["back_urls"]["success"], HTTPS)
        self.assertEqual(cuerpo["auto_return"], "approved")
        self.assertEqual(cuerpo["notification_url"], "https://electorry.cl/pagos/webhook/mercadopago/")
        pago.refresh_from_db()
        self.assertEqual((pago.proveedor, pago.token, pago.estado), ("mercadopago", inicio.token, EstadoPago.INICIADO))

    def test_iniciar_en_desarrollo_local_omite_regreso_automatico_y_webhook(self):
        fake = FakeMP()
        self.iniciar_mp(fake, url="http://localhost:8000/pagos/retorno/mercadopago/")
        cuerpo = fake.llamadas[0][2]
        self.assertNotIn("auto_return", cuerpo)
        self.assertNotIn("notification_url", cuerpo)

    def test_referencia_distinta_en_cada_intento(self):
        t1 = self.iniciar_mp(FakeMP())[1].token
        t2 = self.iniciar_mp(FakeMP())[1].token
        self.assertNotEqual(t1, t2)

    def test_respuesta_sin_init_point_deja_pago_en_error(self):
        with mock.patch.object(MercadoPagoGateway, "_llamar", return_value={"id": "x"}):
            pago, inicio = pagos.iniciar_pago(self.venta, HTTPS, pasarela=self.gw)
        self.assertIsNone(inicio)
        self.assertEqual(pago.estado, EstadoPago.ERROR)
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PENDIENTE_PAGO)

    def test_confirmar_aprobado_informa_monto_y_no_guarda_datos_de_tarjeta(self):
        fake = FakeMP(pagos=[{**APROBADO, "card": {"last_four_digits": "6623"}, "payer": {"email": "x@y.cl"}}])
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            r = self.gw.confirmar("ref-1")
        self.assertTrue(r.aprobado)
        self.assertEqual((r.referencia, r.monto), ("555", 7000))
        self.assertNotIn("card", r.detalle)
        self.assertNotIn("payer", r.detalle)
        self.assertEqual(fake.llamadas[0][3]["external_reference"], "ref-1")

    def test_confirmar_pendiente_si_el_pago_esta_en_proceso_o_no_hay_pagos(self):
        for pagos_api in ([{"id": 1, "status": "in_process"}], []):
            with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=FakeMP(pagos=pagos_api)):
                r = self.gw.confirmar("ref-1")
            self.assertTrue(r.pendiente)
            self.assertFalse(r.aprobado)

    def test_confirmar_rechazado_si_todos_los_pagos_fallaron(self):
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=FakeMP(pagos=[{"id": 9, "status": "rejected"}])):
            r = self.gw.confirmar("ref-1")
        self.assertFalse(r.aprobado)
        self.assertFalse(r.pendiente)

    def test_confirmar_ignora_pagos_de_otra_referencia(self):
        # Defensa en profundidad: aunque la API devolviera un pago ajeno, no se usa.
        ajeno = {"id": 7, "status": "approved", "transaction_amount": 7000, "external_reference": "OTRA-REF"}
        with mock.patch.object(MercadoPagoGateway, "_llamar", return_value={"results": [ajeno]}):
            r = self.gw.confirmar("ref-1")
        self.assertFalse(r.aprobado)
        self.assertTrue(r.pendiente)

    def test_token_desde_request_usa_external_reference_y_nunca_anula_por_url(self):
        from django.test import RequestFactory

        rf = RequestFactory()
        self.assertEqual(self.gw.token_desde_request(rf.get("/r/", {"external_reference": "V1-P1-ab", "status": "failure"})), ("V1-P1-ab", False))
        self.assertEqual(self.gw.token_desde_request(rf.get("/r/", {"external_reference": "null"})), ("", False))
        self.assertEqual(self.gw.token_desde_request(rf.get("/r/")), ("", False))

    def test_llamada_envia_access_token_y_traduce_errores_de_red(self):
        class Resp:
            def read(s): return b'{"ok": true}'
            def __enter__(s): return s
            def __exit__(s, *a): return False

        with mock.patch("urllib.request.urlopen", return_value=Resp()) as uo:
            self.assertEqual(self.gw._llamar("GET", "/v1/payments/1"), {"ok": True})
        self.assertEqual(uo.call_args.args[0].get_header("Authorization"), "Bearer token-de-prueba")
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("sin red")):
            with self.assertRaises(PasarelaError):
                self.gw._llamar("GET", "/v1/payments/1")

    @override_settings(MERCADOPAGO_ACCESS_TOKEN="")
    def test_sin_access_token_falla_con_mensaje_claro(self):
        with self.assertRaisesMessage(PasarelaError, "MERCADOPAGO_ACCESS_TOKEN"):
            self.gw._llamar("GET", "/v1/payments/1")


class FlujoDePagoMercadoPagoTests(BaseMP):
    def test_flujo_completo_aprobado_marca_venta_pagada(self):
        pago, inicio = self.iniciar_mp(FakeMP())
        p = self.confirmar_mp(FakeMP(pagos=[APROBADO]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.APROBADO)
        self.assertEqual(p.referencia, "555")
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PAGADA)

    def test_confirmacion_idempotente(self):
        _, inicio = self.iniciar_mp(FakeMP())
        self.confirmar_mp(FakeMP(pagos=[APROBADO]), inicio.token)
        fake = FakeMP(pagos=[APROBADO])
        self.confirmar_mp(fake, inicio.token)
        self.assertEqual(fake.llamadas, [])  # ya aprobado: no se vuelve a consultar al proveedor

    def test_monto_cobrado_distinto_no_paga_la_venta(self):
        _, inicio = self.iniciar_mp(FakeMP())
        p = self.confirmar_mp(FakeMP(pagos=[{**APROBADO, "transaction_amount": 100}]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.RECHAZADO)
        self.assertEqual(p.detalle["alerta"], "monto_no_coincide")
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PENDIENTE_PAGO)

    def test_pago_pendiente_queda_iniciado_y_luego_se_aprueba(self):
        _, inicio = self.iniciar_mp(FakeMP())
        p = self.confirmar_mp(FakeMP(pagos=[{"id": 555, "status": "in_process"}]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.INICIADO)
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PENDIENTE_PAGO)
        p = self.confirmar_mp(FakeMP(pagos=[APROBADO]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.APROBADO)

    def test_cliente_que_vuelve_sin_pagar_no_cierra_el_pago(self):
        _, inicio = self.iniciar_mp(FakeMP())
        p = self.confirmar_mp(FakeMP(pagos=[]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.INICIADO)  # si paga después, el aviso lo confirmará

    def test_rechazado_puede_aprobarse_despues_si_el_cliente_reintenta_en_mercado_pago(self):
        _, inicio = self.iniciar_mp(FakeMP())
        p = self.confirmar_mp(FakeMP(pagos=[{"id": 1, "status": "rejected"}]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.RECHAZADO)
        p = self.confirmar_mp(FakeMP(pagos=[APROBADO, {"id": 1, "status": "rejected"}]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.APROBADO)
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PAGADA)

    def test_webpay_no_reabre_pagos_rechazados(self):
        self.assertFalse(WebpayGateway.reabrir_rechazados)
        self.assertTrue(MercadoPagoGateway.reabrir_rechazados)

    def test_doble_pago_por_dos_medios_se_senala_para_reembolso(self):
        # El cliente dejó abierto Mercado Pago, pagó antes por Webpay y después se aprueba también el de Mercado Pago.
        _, inicio = self.iniciar_mp(FakeMP())
        Pago.objects.create(venta=self.venta, proveedor="webpay", token="tbk-1", monto=7000, estado=EstadoPago.APROBADO)
        ventas.marcar_pagada(self.venta.pk, referencia="webpay:1")
        with self.assertLogs("electorry.pagos", level="ERROR"):
            p = self.confirmar_mp(FakeMP(pagos=[APROBADO]), inicio.token)
        self.assertEqual(p.detalle["alerta"], "doble_pago")
        self.assertEqual(Pago.objects.filter(estado=EstadoPago.APROBADO).count(), 2)
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PAGADA)

    def test_pago_aprobado_sobre_venta_cancelada_no_revienta_y_queda_alertado(self):
        _, inicio = self.iniciar_mp(FakeMP())
        ventas.cancelar_venta(self.venta.pk, self.cliente)
        with self.assertLogs("electorry.pagos", level="ERROR"):
            p = self.confirmar_mp(FakeMP(pagos=[APROBADO]), inicio.token)
        self.assertEqual(p.estado, EstadoPago.APROBADO)  # el dinero se cobró: queda registrado
        self.assertEqual(p.detalle["alerta"], "venta_no_pagable")
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.CANCELADA)

    def test_webpay_tambien_valida_el_monto_cobrado(self):
        pago = Pago.objects.create(venta=self.venta, proveedor="webpay", token="tbk-2", monto=7000)
        resp = {"status": "AUTHORIZED", "response_code": 0, "amount": 1, "authorization_code": "123"}
        with mock.patch.object(WebpayGateway, "_llamar", return_value=resp):
            p = pagos.confirmar_pago("tbk-2", pasarela=WebpayGateway())
        self.assertEqual(p.estado, EstadoPago.RECHAZADO)
        self.assertEqual(p.detalle["alerta"], "monto_no_coincide")
        self.assertEqual(pago.pk, p.pk)


class WebhookMercadoPagoTests(BaseMP):
    def setUp(self):
        super().setUp()
        self.pago, self.inicio = self.iniciar_mp(FakeMP())
        self.url = reverse("pagos:webhook", args=["mercadopago"])

    def post(self, fake, data_id="555", tipo="payment", firma="auto", client=None):
        firma = firmar(data_id) if firma == "auto" else firma
        cabeceras = {"HTTP_X_SIGNATURE": f"ts=1700000000,v1={firma}", "HTTP_X_REQUEST_ID": "req-1"}
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            return (client or self.client).post(f"{self.url}?data.id={quote(data_id, safe='')}&type={tipo}", data="{}", content_type="application/json", **cabeceras)

    def test_aviso_firmado_confirma_el_pago_sin_que_el_cliente_vuelva(self):
        fake = FakeMP(pagos=[APROBADO], referencia_webhook=self.inicio.token)
        r = self.post(fake)
        self.assertEqual(r.status_code, 200)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, EstadoPago.APROBADO)
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PAGADA)
        self.assertEqual(fake.rutas(), ["/v1/payments/555", "/v1/payments/search"])

    def test_aviso_repetido_es_idempotente(self):
        fake = FakeMP(pagos=[APROBADO], referencia_webhook=self.inicio.token)
        self.assertEqual(self.post(fake).status_code, 200)
        self.assertEqual(self.post(fake).status_code, 200)
        self.assertEqual(Pago.objects.filter(estado=EstadoPago.APROBADO).count(), 1)

    def test_firma_invalida_es_rechazada_y_no_consulta_ni_paga(self):
        fake = FakeMP(pagos=[APROBADO], referencia_webhook=self.inicio.token)
        r = self.post(fake, firma="0" * 64)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(fake.llamadas, [])
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, EstadoPago.INICIADO)

    def test_firma_hecha_con_otro_secreto_es_rechazada(self):
        r = self.post(FakeMP(), firma=firmar("555", secreto="otro-secreto"))
        self.assertEqual(r.status_code, 401)

    def test_sin_cabecera_de_firma_es_rechazado(self):
        r = self.client.post(f"{self.url}?data.id=555&type=payment", data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET="")
    def test_sin_secreto_configurado_se_rechaza_todo(self):
        with self.assertLogs("electorry.pagos", level="ERROR"):
            self.assertEqual(self.post(FakeMP()).status_code, 401)

    def test_evento_que_no_es_pago_se_ignora_con_200(self):
        fake = FakeMP()
        self.assertEqual(self.post(fake, tipo="merchant_order").status_code, 200)
        self.assertEqual(fake.llamadas, [])

    def test_id_no_numerico_no_llega_a_la_url_de_la_api(self):
        fake = FakeMP()
        self.assertEqual(self.post(fake, data_id="../users").status_code, 200)  # la firma es válida (la hizo MP) pero el id no es numérico
        self.assertEqual(fake.llamadas, [])

    def test_si_mercado_pago_no_responde_se_pide_reintento(self):
        def cae(gw, *a, **k):
            raise PasarelaError("timeout")

        self.assertEqual(self.post(cae).status_code, 503)

    def test_si_falla_la_consulta_del_pago_se_pide_reintento(self):
        fake = FakeMP(referencia_webhook=self.inicio.token)
        fake.falla_busqueda = True
        self.assertEqual(self.post(fake).status_code, 503)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, EstadoPago.INICIADO)

    def test_pago_de_otra_tienda_o_desconocido_responde_200_para_que_no_reintente(self):
        fake = FakeMP(pagos=[APROBADO], referencia_webhook="REF-QUE-NO-EXISTE")
        self.assertEqual(self.post(fake).status_code, 200)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, EstadoPago.INICIADO)

    def test_solo_acepta_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_no_exige_csrf_ni_sesion(self):
        fake = FakeMP(pagos=[APROBADO], referencia_webhook=self.inicio.token)
        self.assertEqual(self.post(fake, client=Client(enforce_csrf_checks=True)).status_code, 200)

    def test_proveedor_desconocido_o_sin_webhook_da_404(self):
        self.assertEqual(self.client.post(reverse("pagos:webhook", args=["inventado"])).status_code, 404)
        self.assertEqual(self.client.post(reverse("pagos:webhook", args=["webpay"])).status_code, 404)


class ElegirMedioDePagoTests(BaseMP):
    def url(self):
        return reverse("pagos:iniciar", args=[self.venta.pk])

    def test_con_dos_medios_el_cliente_elige(self):
        self.login(self.cliente)
        r = self.client.get(self.url())
        self.assertContains(r, "Elige cómo pagar")
        self.assertContains(r, 'value="webpay"')
        self.assertContains(r, 'value="mercadopago"')
        self.assertContains(r, "Mercado Pago")

    @override_settings(PAYMENT_GATEWAYS=["mercadopago"])
    def test_con_un_solo_medio_no_pregunta(self):
        self.login(self.cliente)
        self.assertNotContains(self.client.get(self.url()), "Elige cómo pagar")
        fake = FakeMP()
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            r = self.client.post(self.url())  # sin «proveedor»
        self.assertRedirects(r, INIT_POINT, fetch_redirect_response=False)

    def test_elegir_mercado_pago_redirige_a_su_checkout(self):
        self.login(self.cliente)
        fake = FakeMP()
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            r = self.client.post(self.url(), {"proveedor": "mercadopago"})
        self.assertRedirects(r, INIT_POINT, fetch_redirect_response=False)
        pago = Pago.objects.get()
        self.assertEqual(pago.proveedor, "mercadopago")
        back = fake.llamadas[0][2]["back_urls"]["success"]
        self.assertTrue(back.endswith(reverse("pagos:retorno_proveedor", args=["mercadopago"])))

    def test_elegir_webpay_usa_la_ruta_rest_de_transbank_y_redirige_por_post(self):
        self.login(self.cliente)
        resp = {"token": "tbk-tok", "url": "https://webpay3gint.transbank.cl/webpayserver/initTransaction"}
        with mock.patch.object(WebpayGateway, "_llamar", return_value=resp) as llamar:
            r = self.client.post(self.url(), {"proveedor": "webpay"})
        self.assertContains(r, 'name="token_ws" value="tbk-tok"')
        self.assertEqual(llamar.call_args.args[:2], ("POST", RUTA_WEBPAY))
        self.assertEqual(Pago.objects.get().proveedor, "webpay")

    def test_ruta_de_webpay_coincide_con_la_referencia_oficial(self):
        self.assertEqual(RUTA_WEBPAY, "/rswebpaytransaction/api/webpay/v1.2/transactions")

    def test_medio_no_habilitado_o_vacio_no_crea_pago(self):
        self.login(self.cliente)
        for datos in ({"proveedor": "sandbox"}, {"proveedor": "inventado"}, {}):
            r = self.client.post(self.url(), datos)
            self.assertRedirects(r, self.url(), fetch_redirect_response=False)
        self.assertEqual(Pago.objects.count(), 0)

    def test_el_retorno_usa_la_url_publica_configurada(self):
        self.login(self.cliente)
        fake = FakeMP()
        with override_settings(PAYMENT_PUBLIC_BASE_URL="https://abc.ngrok-free.app/"):
            with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
                self.client.post(self.url(), {"proveedor": "mercadopago"})
        cuerpo = fake.llamadas[0][2]
        self.assertEqual(cuerpo["back_urls"]["success"], "https://abc.ngrok-free.app/pagos/retorno/mercadopago/")
        self.assertEqual(cuerpo["notification_url"], "https://abc.ngrok-free.app/pagos/webhook/mercadopago/")

    def test_cliente_ajeno_no_puede_pagar_compra_de_otro(self):  # S1
        self.login(self.cliente2)
        self.assertEqual(self.client.post(self.url(), {"proveedor": "mercadopago"}).status_code, 404)


class RetornoMercadoPagoTests(BaseMP):
    def retorno(self, token, fake, **extra):
        self.login(self.cliente)
        url = reverse("pagos:retorno_proveedor", args=["mercadopago"])
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=fake):
            return self.client.get(url, {"external_reference": token, "payment_id": "555", "status": "approved", **extra}, follow=True)

    def test_retorno_aprobado_confirma_y_muestra_exito(self):
        _, inicio = self.iniciar_mp(FakeMP())
        r = self.retorno(inicio.token, FakeMP(pagos=[APROBADO]))
        self.assertContains(r, "Pago exitoso")
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PAGADA)

    def test_no_se_confia_en_el_estado_de_la_url(self):
        _, inicio = self.iniciar_mp(FakeMP())
        r = self.retorno(inicio.token, FakeMP(pagos=[]), status="approved")  # la URL dice «approved», la API no
        self.assertNotContains(r, "Pago exitoso")
        self.assertContains(r, "Aún no recibimos la confirmación")
        self.venta.refresh_from_db()
        self.assertEqual(self.venta.estado, EstadoVenta.PENDIENTE_PAGO)

    def test_pago_de_una_venta_barata_no_sirve_para_pagar_otra(self):
        otra = ventas.crear_venta(cliente=self.cliente, lineas=[{"producto": self.producto2, "cantidad": 1}], datos_entrega=ENTREGA)  # $25.000
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=FakeMP()):
            _, inicio_otra = pagos.iniciar_pago(otra, HTTPS, pasarela=self.gw)
        # El cliente presenta un pago aprobado de $7.000 contra la referencia de la venta de $25.000
        p = self.confirmar_mp(FakeMP(pagos=[APROBADO]), inicio_otra.token)
        self.assertEqual(p.estado, EstadoPago.RECHAZADO)
        otra.refresh_from_db()
        self.assertEqual(otra.estado, EstadoVenta.PENDIENTE_PAGO)

    def test_retorno_sin_referencia(self):
        self.login(self.cliente)
        r = self.client.get(reverse("pagos:retorno_proveedor", args=["mercadopago"]), {"external_reference": "null"}, follow=True)
        self.assertContains(r, "No recibimos información del pago")

    def test_retorno_con_referencia_desconocida_da_404(self):
        self.login(self.cliente)
        with mock.patch.object(MercadoPagoGateway, "_llamar", autospec=True, side_effect=FakeMP()):
            r = self.client.get(reverse("pagos:retorno_proveedor", args=["mercadopago"]), {"external_reference": "no-existe"})
        self.assertEqual(r.status_code, 404)

    def test_retorno_de_proveedor_inexistente_da_404(self):
        self.assertEqual(self.client.get(reverse("pagos:retorno_proveedor", args=["inventado"]), {"token_ws": "x"}).status_code, 404)

    def test_la_pasarela_de_mercado_pago_esta_registrada_y_en_el_checkout(self):
        self.assertIsInstance(obtener_pasarela("mercadopago"), MercadoPagoGateway)
        self.assertEqual([n for n, _ in pasarelas_habilitadas()], ["webpay", "mercadopago"])
        self.assertEqual(OrdenPago("V1-P1", 1000, "s").monto, 1000)
