"""Pruebas del histórico de demostración para los reportes (``seed_reportes_demo``)."""
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.caja.test_sucursales import _login_con_rol
from apps.transacciones.models import Transaccion

from . import services
from .management.commands.seed_reportes_demo import MARCA


def _sembrar(*args):
    salida = StringIO()
    call_command('seed_reportes_demo', *args, stdout=salida)
    return salida.getvalue()


class SinDatosBaseTests(TestCase):
    def test_pide_correr_seed_datos_demo_primero(self):
        with self.assertRaisesMessage(CommandError, 'seed_datos_demo'):
            _sembrar()
        self.assertFalse(Transaccion.objects.exists())


class SeedReportesDemoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_datos_demo', stdout=StringIO())

    def historico(self):
        return Transaccion.objects.filter(observacion=MARCA)

    def test_carga_un_historico_variado(self):
        _sembrar()
        operaciones = self.historico()
        self.assertEqual(operaciones.count(), 90)
        self.assertEqual({t.tipo for t in operaciones}, {'COMPRA', 'VENTA', 'CAMBIO'})
        self.assertEqual({t.moneda.codigo for t in operaciones}, {'USD', 'EUR', 'BRL'})
        self.assertEqual({t.modalidad for t in operaciones}, {'DIGITAL', 'PRESENCIAL', 'TERMINAL'})
        self.assertTrue({'EXITOSA', 'CANCELADA'} <= {t.estado for t in operaciones})
        self.assertGreater(operaciones.filter(estado='EXITOSA').count(), 60)
        # repartidas en el tiempo, ninguna en el futuro
        fechas = [t.fecha_hora for t in operaciones]
        self.assertLessEqual(max(fechas), timezone.now())
        self.assertGreater(max(fechas) - min(fechas), timedelta(days=30))

    def test_las_comisiones_son_las_del_cliente(self):
        _sembrar()
        for t in self.historico().select_related('cliente'):
            esperado = Transaccion.COMISION_POR_PREFERENCIA[t.cliente.preferencia_tipo_cambio]
            self.assertEqual(t.comision_porcentaje, esperado)
            self.assertGreater(t.monto_comision, 0)
            if t.tipo == 'CAMBIO':
                self.assertIsNotNone(t.moneda_destino)
                self.assertNotEqual(t.moneda_destino, t.moneda)
                self.assertGreater(t.cantidad_destino, 0)
            else:
                self.assertIsNone(t.moneda_destino)

    def test_solo_las_anulables_quedan_anuladas(self):
        _sembrar('--cantidad', '400')
        anuladas = self.historico().filter(estado='ANULADA')
        self.assertTrue(anuladas.exists())
        self.assertFalse(anuladas.filter(modalidad='DIGITAL').exists())

    def test_es_idempotente(self):
        _sembrar()
        salida = _sembrar()
        self.assertIn('ya estaba cargado', salida)
        self.assertEqual(self.historico().count(), 90)

    def test_es_el_mismo_historico_en_cada_instalacion(self):
        _sembrar()
        primero = sorted((t.tipo, t.moneda.codigo, t.cantidad, t.estado) for t in self.historico())
        self.historico().delete()
        _sembrar()
        segundo = sorted((t.tipo, t.moneda.codigo, t.cantidad, t.estado) for t in self.historico())
        self.assertEqual(primero, segundo)

    def test_no_toca_saldos_ni_stock(self):
        from apps.banco.models import CuentaBancaria
        from apps.caja.models import StockBillete
        saldos = list(CuentaBancaria.objects.values_list('id', 'saldo'))
        stock = list(StockBillete.objects.values_list('id', 'cantidad'))
        _sembrar()
        self.assertEqual(list(CuentaBancaria.objects.values_list('id', 'saldo')), saldos)
        self.assertEqual(list(StockBillete.objects.values_list('id', 'cantidad')), stock)

    def test_los_reportes_funcionan_con_el_historico(self):
        _sembrar()
        datos = services.ganancias(services.Filtros())
        propias = self.historico().filter(estado='EXITOSA')
        self.assertGreaterEqual(datos['total']['operaciones'], propias.count())
        self.assertEqual(
            sum(f['comision'] for f in datos['por_moneda']), datos['total']['comision']
        )
        self.assertGreater(len(datos['por_periodo']), 10)
        self.client.force_login(_login_con_rol('adm_seed', 'administrador'))
        for nombre in ('reporte_transacciones', 'reporte_ganancias'):
            self.assertEqual(self.client.get(reverse(nombre)).status_code, 200)
            for formato in ('pdf', 'excel', 'csv'):
                self.assertEqual(self.client.get(reverse(nombre), {'formato': formato}).status_code, 200)

    def test_cantidad_invalida(self):
        with self.assertRaises(CommandError):
            _sembrar('--cantidad', '0')
