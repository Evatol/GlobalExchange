from django.urls import path

from .views import reporte_ganancias_view, reporte_transacciones_view

urlpatterns = [
    path('transacciones/', reporte_transacciones_view, name='reporte_transacciones'),
    path('ganancias/', reporte_ganancias_view, name='reporte_ganancias'),
]
