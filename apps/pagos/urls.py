from django.urls import path

from . import views

app_name = "pagos"

urlpatterns = [
    path("iniciar/<int:venta_id>/", views.iniciar, name="iniciar"),
    path("retorno/", views.retorno, name="retorno"),  # predeterminada (enlaces antiguos)
    path("retorno/<str:proveedor>/", views.retorno, name="retorno_proveedor"),
    path("webhook/<str:proveedor>/", views.webhook, name="webhook"),
    path("sandbox/<str:token>/", views.sandbox, name="sandbox"),
]
