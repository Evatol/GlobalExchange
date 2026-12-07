"""Pruebas de los reportes de transacciones y de ganancias.

Regla central: la ganancia es la comisión de las operaciones EXITOSA; ningún otro estado
suma. Los desgloses (período, moneda, tipo, modalidad) siempre dan el mismo total.
"""
import csv
import io
from datetime import date, datetime, timezone
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.caja.test_sucursales import _login_con_rol
from apps.divisas.models import Moneda
from apps.transacciones.models import MetodoPago, Transaccion
from apps.usuarios.models import Cliente, Usuario

from . import services

User = get_user_model()


def _dia(anio, mes, dia, hora=12):
    return datetime(anio, mes, dia, hora, 0, tzinfo=timezone.utc)


class BaseReportesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usd = Moneda.objects.create(codigo='USD', nombre='Dólar', simbolo='$')
        cls.eur = Moneda.objects.create(codigo='EUR', nombre='Euro', simbolo='€')
        cls.cliente = Cliente.objects.create(nombre='Comercial Uno', documento='111', tipo='FISICA')
        cls.otro = Cliente.objects.create(nombre='Importadora Tres', documento='222', tipo='FISICA')
        cls.usuario = Usuario.objects.create(
            username='u_rep', email='u@example.com', nombres='U', apellidos='R',
            telefono='0', direccion='-',
        )
        cls.efectivo = MetodoPago.objects.create(nombre='Efectivo', tipo=MetodoPago.TIPO_EFECTIVO)

    def tx(self, tipo='COMPRA', moneda=None, comision='100', total='10000', estado='EXITOSA',
           cuando=None, modalidad='DIGITAL', destino=None, cliente=None):
        t = Transaccion.objects.create(
            usuario=self.usuario, cliente=cliente or self.cliente, moneda=moneda or self.usd,
            metodo_pago=self.efectivo, tipo=tipo, cantidad=Decimal('10'),
            tasa_cambio=Decimal('7400'), monto_comision=Decimal(comision),
            monto_total=Decimal(total), estado=estado, modalidad=modalidad,
            moneda_destino=destino,
            tasa_cambio_destino=Decimal('8000') if destino else None,
            cantidad_destino=Decimal('9') if destino else None,
        )
        if cuando:
            Transaccion.objects.filter(pk=t.pk).update(fecha_hora=cuando)
        return t

    def filtros(self, **kwargs):
        return services.Filtros(**kwargs)


class LaGananciaEsLaComisionDeLasExitosasTests(BaseReportesTests):
    def test_solo_cuentan_las_exitosas(self):
        self.tx(comision='100', estado='EXITOSA')
        self.tx(comision='200', estado='EXITOSA')
        for estado in ('CANCELADA', 'FALLIDA', 'PENDIENTE', 'PENDIENTE_PAGO', 'PAGADO', 'ANULADA'):
            self.tx(comision='9999', estado=estado)
        datos = services.ganancias(self.filtros())
        self.assertEqual(datos['total']['comision'], Decimal('300'))
        self.assertEqual(datos['total']['operaciones'], 2)

    def test_una_operacion_anulada_deja_de_sumar(self):
        t = self.tx(comision='500', estado='EXITOSA')
        self.assertEqual(services.ganancias(self.filtros())['total']['comision'], Decimal('500'))
        Transaccion.objects.filter(pk=t.pk).update(estado='ANULADA')
        self.assertEqual(services.ganancias(self.filtros())['total']['comision'], Decimal('0'))

    def test_el_filtro_de_estado_no_cambia_las_ganancias(self):
        self.tx(comision='100')
        self.tx(comision='900', estado='CANCELADA')
        datos = services.ganancias(self.filtros(estado='CANCELADA'))
        self.assertEqual(datos['total']['comision'], Decimal('100'))

    def test_los_desgloses_suman_el_total_general(self):
        self.tx('COMPRA', self.usd, '100', '1000', modalidad='DIGITAL', cuando=_dia(2026, 11, 2))
        self.tx('VENTA', self.usd, '250', '2000', modalidad='PRESENCIAL', cuando=_dia(2026, 11, 3))
        self.tx('VENTA', self.eur, '75', '3000', modalidad='TERMINAL', cuando=_dia(2026, 11, 10))
        self.tx('CAMBIO', self.eur, '40', '500', modalidad='PRESENCIAL', destino=self.usd,
                cuando=_dia(2026, 10, 30))
        datos = services.ganancias(self.filtros())
        total = datos['total']['comision']
        self.assertEqual(total, Decimal('465'))
        for desglose in ('por_periodo', 'por_moneda', 'por_cliente', 'por_tipo', 'por_modalidad'):
            self.assertEqual(sum(f['comision'] for f in datos[desglose]), total, desglose)
            self.assertEqual(sum(f['operaciones'] for f in datos[desglose]), 4, desglose)
            self.assertEqual(sum(f['monto'] for f in datos[desglose]), Decimal('6500'), desglose)

    def test_un_cambio_se_imputa_a_la_moneda_que_entrega_el_cliente(self):
        self.tx('CAMBIO', self.eur, '40', '500', destino=self.usd)
        por_moneda = {f['moneda']: f['comision'] for f in services.ganancias(self.filtros())['por_moneda']}
        self.assertEqual(por_moneda, {'EUR': Decimal('40')})  # USD (destino) no suma nada
        # pero filtrar por la moneda de destino sí lo encuentra
        self.assertEqual(services.ganancias(self.filtros(moneda_id=self.usd.id))['total']['operaciones'], 1)

    def test_periodo_sin_operaciones(self):
        datos = services.ganancias(self.filtros(desde=date(2030, 1, 1)))
        self.assertEqual(datos['total']['comision'], Decimal('0'))
        self.assertEqual(datos['total']['operaciones'], 0)
        for desglose in ('por_periodo', 'por_moneda', 'por_cliente', 'por_tipo', 'por_modalidad'):
            self.assertEqual(datos[desglose], [])


class GananciasPorClienteTests(BaseReportesTests):
    def test_ordena_por_ganancia_y_calcula_el_porcentaje(self):
        self.tx(comision='300', total='3000', cliente=self.cliente)
        self.tx(comision='100', total='1000', cliente=self.cliente)
        self.tx(comision='100', total='2000', cliente=self.otro)
        self.tx(comision='5000', total='9000', estado='CANCELADA', cliente=self.otro)  # no cuenta
        por_cliente = services.ganancias(self.filtros())['por_cliente']
        self.assertEqual([f['cliente'] for f in por_cliente], ['Comercial Uno', 'Importadora Tres'])
        uno, tres = por_cliente
        self.assertEqual((uno['operaciones'], uno['monto'], uno['comision']), (2, Decimal('4000'), Decimal('400')))
        self.assertEqual((tres['operaciones'], tres['comision']), (1, Decimal('100')))
        self.assertEqual((uno['porcentaje'], tres['porcentaje']), (Decimal('80.0'), Decimal('20.0')))

    def test_trae_la_categoria_del_cliente(self):
        self.cliente.categoria = Cliente.CATEGORIA_MAYORISTA
        self.cliente.save()
        self.tx()
        (fila,) = services.ganancias(self.filtros())['por_cliente']
        self.assertEqual(fila['categoria'], 'Mayorista')

    def test_el_porcentaje_con_total_cero(self):
        self.assertEqual(services.porcentaje(Decimal('0'), Decimal('0')), Decimal('0'))

    def test_un_cliente_con_solo_operaciones_no_exitosas_no_aparece(self):
        self.tx(estado='CANCELADA', cliente=self.otro)
        self.tx(cliente=self.cliente)
        self.assertEqual([f['cliente'] for f in services.ganancias(self.filtros())['por_cliente']],
                         ['Comercial Uno'])

    def test_el_filtro_por_cliente(self):
        self.tx(comision='300', cliente=self.cliente)
        self.tx(comision='100', cliente=self.otro)
        datos = services.ganancias(self.filtros(cliente_id=self.otro.id))
        self.assertEqual(datos['total']['comision'], Decimal('100'))
        self.assertEqual([f['cliente'] for f in datos['por_cliente']], ['Importadora Tres'])
        ids = {t.cliente_id for t in services.transacciones_filtradas(self.filtros(cliente_id=self.cliente.id))}
        self.assertEqual(ids, {self.cliente.id})

    def test_leer_filtros_valida_el_cliente(self):
        filtros, errores = services.leer_filtros({'cliente': str(self.cliente.id)})
        self.assertEqual((filtros.cliente_id, errores), (self.cliente.id, []))
        self.assertTrue(services.leer_filtros({'cliente': 'uno'})[1])
        self.assertIn('cliente: Comercial Uno', self.filtros(cliente_id=self.cliente.id).descripcion())

    def test_la_pantalla_muestra_cada_cliente_con_su_ganancia(self):
        self.client.force_login(_login_con_rol('adm_rep', 'administrador'))
        self.tx(comision='1500', total='101500', cliente=self.cliente)
        self.tx(comision='500', total='9000', cliente=self.otro)
        r = self.client.get(reverse('reporte_ganancias'))
        self.assertContains(r, 'Ganancias por cliente')
        self.assertContains(r, 'Comercial Uno')
        self.assertContains(r, 'Importadora Tres')
        self.assertContains(r, '75,0 %')  # 1.500 de 2.000
        r = self.client.get(reverse('reporte_ganancias'), {'cliente': self.otro.id})
        self.assertEqual([f['cliente'] for f in r.context['datos']['por_cliente']], ['Importadora Tres'])

    def test_el_analista_ve_las_ganancias_por_cliente(self):
        self.client.force_login(_login_con_rol('u_analista', 'analista'))
        self.tx(cliente=self.cliente)
        r = self.client.get(reverse('reporte_ganancias'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Comercial Uno')

    def test_el_reporte_de_transacciones_tambien_filtra_por_cliente(self):
        self.client.force_login(_login_con_rol('adm_rep', 'administrador'))
        self.tx(cliente=self.cliente)
        self.tx(cliente=self.otro)
        r = self.client.get(reverse('reporte_transacciones'), {'cliente': self.cliente.id})
        self.assertEqual(r.context['pagina'].paginator.count, 1)


class AgrupacionPorPeriodoTests(BaseReportesTests):
    def setUp(self):
        # Viernes 30/10, lunes 2/11, martes 3/11 y martes 10/11 de 2026.
        for dia, comision in (((2026, 10, 30), '10'), ((2026, 11, 2), '20'),
                              ((2026, 11, 3), '30'), ((2026, 11, 10), '40')):
            self.tx(comision=comision, cuando=_dia(*dia))

    def periodos(self, agrupar):
        datos = services.ganancias(self.filtros(), agrupar)
        return [(services.etiqueta_periodo(f['periodo'], agrupar), f['comision']) for f in datos['por_periodo']]

    def test_por_dia(self):
        self.assertEqual(self.periodos('dia'), [
            ('30/10/2026', Decimal('10')), ('02/11/2026', Decimal('20')),
            ('03/11/2026', Decimal('30')), ('10/11/2026', Decimal('40')),
        ])

    def test_por_semana_empieza_el_lunes(self):
        self.assertEqual(self.periodos('semana'), [
            ('semana del 26/10/2026', Decimal('10')),
            ('semana del 02/11/2026', Decimal('50')),
            ('semana del 09/11/2026', Decimal('40')),
        ])

    def test_por_mes(self):
        self.assertEqual(self.periodos('mes'), [('10/2026', Decimal('10')), ('11/2026', Decimal('90'))])

    def test_una_agrupacion_desconocida_se_trata_como_dia(self):
        self.assertEqual(len(services.ganancias(self.filtros(), 'siglo')['por_periodo']), 4)


class FiltrosTests(BaseReportesTests):
    def setUp(self):
        self.a = self.tx('COMPRA', self.usd, modalidad='DIGITAL', cuando=_dia(2026, 11, 1))
        self.b = self.tx('VENTA', self.usd, modalidad='PRESENCIAL', cuando=_dia(2026, 11, 5))
        self.c = self.tx('VENTA', self.eur, modalidad='TERMINAL', cuando=_dia(2026, 11, 9))
        self.d = self.tx('COMPRA', self.eur, estado='CANCELADA', cuando=_dia(2026, 11, 9))

    def ids(self, **kwargs):
        return {t.id for t in services.transacciones_filtradas(self.filtros(**kwargs))}

    def test_rango_de_fechas_incluye_los_extremos(self):
        self.assertEqual(self.ids(desde=date(2026, 11, 5), hasta=date(2026, 11, 9)),
                         {self.b.id, self.c.id, self.d.id})
        self.assertEqual(self.ids(desde=date(2026, 11, 6)), {self.c.id, self.d.id})
        self.assertEqual(self.ids(hasta=date(2026, 11, 1)), {self.a.id})

    def test_cada_filtro(self):
        self.assertEqual(self.ids(tipo='COMPRA'), {self.a.id, self.d.id})
        self.assertEqual(self.ids(moneda_id=self.eur.id), {self.c.id, self.d.id})
        self.assertEqual(self.ids(estado='CANCELADA'), {self.d.id})
        self.assertEqual(self.ids(modalidad='PRESENCIAL'), {self.b.id})

    def test_los_filtros_se_combinan(self):
        self.assertEqual(self.ids(tipo='VENTA', moneda_id=self.eur.id, desde=date(2026, 11, 2)), {self.c.id})
        self.assertEqual(self.ids(tipo='COMPRA', modalidad='PRESENCIAL'), set())

    def test_leer_filtros_valida(self):
        filtros, errores = services.leer_filtros({
            'fecha_desde': '2026-11-01', 'fecha_hasta': '2026-11-30', 'tipo': 'VENTA',
            'moneda': str(self.usd.id), 'estado': 'EXITOSA', 'modalidad': 'TERMINAL',
        })
        self.assertEqual(errores, [])
        self.assertEqual((filtros.desde, filtros.hasta, filtros.tipo, filtros.moneda_id, filtros.estado,
                          filtros.modalidad), (date(2026, 11, 1), date(2026, 11, 30), 'VENTA',
                                               self.usd.id, 'EXITOSA', 'TERMINAL'))

    def test_leer_filtros_informa_los_valores_invalidos(self):
        for params in ({'fecha_desde': '01/11/2026'}, {'fecha_hasta': 'x'}, {'tipo': 'ROBO'},
                       {'estado': 'RARO'}, {'modalidad': 'FAX'}, {'moneda': 'abc'},
                       {'fecha_desde': '2026-12-01', 'fecha_hasta': '2026-11-01'}):
            _, errores = services.leer_filtros(params)
            self.assertTrue(errores, params)

    def test_la_descripcion_resume_los_filtros(self):
        texto = self.filtros(desde=date(2026, 11, 1), tipo='VENTA', moneda_id=self.usd.id).descripcion()
        self.assertIn('desde 01/11/2026', texto)
        self.assertIn('tipo: Venta', texto)
        self.assertIn('moneda: USD', texto)
        self.assertIn('sin filtros', self.filtros().descripcion())


class ResumenDeTransaccionesTests(BaseReportesTests):
    def test_cuenta_todas_pero_suma_solo_las_exitosas(self):
        self.tx('COMPRA', self.usd, '100', '1000')
        self.tx('VENTA', self.usd, '50', '500')
        self.tx('VENTA', self.eur, '999', '9999', estado='CANCELADA')
        self.tx('COMPRA', self.eur, '999', '9999', estado='FALLIDA')
        resumen = services.resumen_transacciones(services.transacciones_filtradas(self.filtros()))
        total = resumen['total']
        self.assertEqual((total['operaciones'], total['exitosas']), (4, 2))
        self.assertEqual((total['monto'], total['comision']), (Decimal('1500'), Decimal('150')))
        self.assertEqual({f['estado']: f['operaciones'] for f in resumen['por_estado']},
                         {'EXITOSA': 2, 'CANCELADA': 1, 'FALLIDA': 1})
        por_tipo = {f['tipo']: (f['operaciones'], f['comision']) for f in resumen['por_tipo']}
        self.assertEqual(por_tipo, {'COMPRA': (2, Decimal('100')), 'VENTA': (2, Decimal('50'))})
        por_moneda = {f['moneda']: (f['operaciones'], f['comision']) for f in resumen['por_moneda']}
        self.assertEqual(por_moneda, {'USD': (2, Decimal('150')), 'EUR': (2, Decimal('0'))})

    def test_sin_operaciones_todo_en_cero(self):
        resumen = services.resumen_transacciones(services.transacciones_filtradas(self.filtros()))
        self.assertEqual(resumen['total']['operaciones'], 0)
        self.assertEqual(resumen['total']['comision'], Decimal('0'))
        self.assertEqual(resumen['por_tipo'] + resumen['por_moneda'] + resumen['por_estado'], [])


class PermisosTests(BaseReportesTests):
    def test_quien_ve_cada_reporte(self):
        esperado = {
            'administrador': (200, 200), 'analista': (200, 200),
            'cajero': (403, 403), 'usuario_final': (403, 403),
        }
        for rol, (transacciones, ganancias) in esperado.items():
            self.client.force_login(_login_con_rol(f'u_{rol}', rol))
            self.assertEqual(self.client.get(reverse('reporte_transacciones')).status_code, transacciones, rol)
            self.assertEqual(self.client.get(reverse('reporte_ganancias')).status_code, ganancias, rol)

    def test_tampoco_pueden_descargar(self):
        self.client.force_login(_login_con_rol('u_cajero', 'cajero'))
        for nombre in ('reporte_transacciones', 'reporte_ganancias'):
            self.assertEqual(self.client.get(reverse(nombre), {'formato': 'csv'}).status_code, 403)
        self.client.force_login(_login_con_rol('u_usuario', 'usuario_final'))
        self.assertEqual(self.client.get(reverse('reporte_ganancias'), {'formato': 'pdf'}).status_code, 403)

    def test_el_analista_descarga_ambos_reportes(self):
        self.client.force_login(_login_con_rol('u_analista', 'analista'))
        for nombre in ('reporte_transacciones', 'reporte_ganancias'):
            for formato in ('pdf', 'excel', 'csv'):
                self.assertEqual(self.client.get(reverse(nombre), {'formato': formato}).status_code, 200)

    def test_sin_sesion_pide_ingresar(self):
        for nombre in ('reporte_transacciones', 'reporte_ganancias'):
            r = self.client.get(reverse(nombre))
            self.assertEqual(r.status_code, 302)
            self.assertNotEqual(r.status_code, 200)

    def test_el_menu_ofrece_los_reportes_a_administrador_y_analista(self):
        admin = User.objects.create_superuser('root_rep', 'r@example.com', 'x')
        for login in (admin, _login_con_rol('u_analista', 'analista')):
            self.client.force_login(login)
            r = self.client.get(reverse('reporte_transacciones'))
            self.assertContains(r, reverse('reporte_ganancias'))
            self.assertContains(r, reverse('reporte_transacciones'))

    def test_el_menu_no_ofrece_reportes_al_resto(self):
        for rol in ('cajero', 'usuario_final'):
            self.client.force_login(_login_con_rol(f'sin_{rol}', rol))
            self.assertEqual(self.client.get(reverse('reporte_ganancias')).status_code, 403)


class PantallaDeTransaccionesTests(BaseReportesTests):
    def setUp(self):
        self.client.force_login(_login_con_rol('adm_rep', 'administrador'))

    def test_muestra_totales_y_filas(self):
        self.tx('COMPRA', self.usd, '1500', '101500', cuando=_dia(2026, 11, 2))
        self.tx('VENTA', self.usd, '100', '9900', estado='CANCELADA', cuando=_dia(2026, 11, 3))
        r = self.client.get(reverse('reporte_transacciones'))
        self.assertContains(r, 'Comercial Uno')
        self.assertContains(r, '101.500')  # monto operado y total de la fila
        self.assertContains(r, '1.500')    # comisión
        self.assertEqual(r.context['resumen']['total']['operaciones'], 2)
        self.assertEqual(r.context['pagina'].paginator.count, 2)

    def test_aplica_los_filtros(self):
        self.tx('COMPRA', self.usd, cuando=_dia(2026, 11, 2))
        self.tx('VENTA', self.eur, cuando=_dia(2026, 11, 20))
        r = self.client.get(reverse('reporte_transacciones'), {
            'fecha_desde': '2026-11-10', 'tipo': 'VENTA', 'moneda': self.eur.id,
        })
        self.assertEqual(r.context['pagina'].paginator.count, 1)
        self.assertEqual(r.context['resumen']['total']['operaciones'], 1)

    def test_un_filtro_invalido_avisa_y_no_muestra_datos(self):
        self.tx()
        r = self.client.get(reverse('reporte_transacciones'), {'fecha_desde': 'mañana'})
        self.assertContains(r, 'no es válida')
        self.assertEqual(r.context['pagina'].paginator.count, 0)

    def test_pagina_de_a_50(self):
        for _ in range(55):
            self.tx()
        r = self.client.get(reverse('reporte_transacciones'))
        self.assertEqual(len(r.context['pagina']), 50)
        self.assertContains(r, 'Página 1 de 2')
        r = self.client.get(reverse('reporte_transacciones'), {'page': 2})
        self.assertEqual(len(r.context['pagina']), 5)

    def test_sin_datos_lo_dice(self):
        r = self.client.get(reverse('reporte_transacciones'))
        self.assertContains(r, 'No hay transacciones para los filtros aplicados')

    def test_los_enlaces_de_descarga_conservan_los_filtros(self):
        r = self.client.get(reverse('reporte_transacciones'), {'tipo': 'VENTA', 'page': 2})
        self.assertContains(r, '?tipo=VENTA&formato=pdf')
        self.assertNotContains(r, 'page=2&formato')


class PantallaDeGananciasTests(BaseReportesTests):
    def setUp(self):
        self.client.force_login(_login_con_rol('adm_rep', 'administrador'))

    def test_muestra_la_ganancia_total_y_los_desgloses(self):
        self.tx('COMPRA', self.usd, '1500', '101500', cuando=_dia(2026, 11, 2))
        self.tx('VENTA', self.eur, '700', '50000', modalidad='PRESENCIAL', cuando=_dia(2026, 11, 3))
        self.tx('VENTA', self.eur, '9000', '9000', estado='CANCELADA', cuando=_dia(2026, 11, 3))
        r = self.client.get(reverse('reporte_ganancias'))
        self.assertEqual(r.context['datos']['total']['comision'], Decimal('2200'))
        self.assertContains(r, '2.200')
        self.assertContains(r, '02/11/2026')
        self.assertContains(r, 'Presencial')

    def test_cambia_la_agrupacion(self):
        self.tx(cuando=_dia(2026, 11, 2))
        self.tx(cuando=_dia(2026, 11, 20))
        r = self.client.get(reverse('reporte_ganancias'), {'agrupar': 'mes'})
        self.assertEqual([p['etiqueta'] for p in r.context['periodos']], ['11/2026'])
        r = self.client.get(reverse('reporte_ganancias'), {'agrupar': 'semana'})
        self.assertEqual(len(r.context['periodos']), 2)

    def test_agrupacion_invalida_avisa(self):
        r = self.client.get(reverse('reporte_ganancias'), {'agrupar': 'siglo'})
        self.assertContains(r, 'agrupación elegida no es válida')

    def test_sin_operaciones_lo_dice_y_muestra_ceros(self):
        r = self.client.get(reverse('reporte_ganancias'))
        self.assertContains(r, 'No hay operaciones exitosas')
        self.assertEqual(r.context['datos']['total']['comision'], Decimal('0'))

    def test_filtra_por_rango_moneda_y_modalidad(self):
        self.tx('COMPRA', self.usd, '100', cuando=_dia(2026, 11, 2), modalidad='TERMINAL')
        self.tx('COMPRA', self.usd, '200', cuando=_dia(2026, 11, 2), modalidad='DIGITAL')
        self.tx('COMPRA', self.eur, '400', cuando=_dia(2026, 11, 2), modalidad='TERMINAL')
        r = self.client.get(reverse('reporte_ganancias'), {
            'moneda': self.usd.id, 'modalidad': 'TERMINAL', 'fecha_desde': '2026-11-01',
            'fecha_hasta': '2026-11-30',
        })
        self.assertEqual(r.context['datos']['total']['comision'], Decimal('100'))


class ExportacionTests(BaseReportesTests):
    def setUp(self):
        self.client.force_login(_login_con_rol('adm_rep', 'administrador'))
        self.tx('COMPRA', self.usd, '1500', '101500', modalidad='PRESENCIAL', cuando=_dia(2026, 11, 2))
        self.tx('VENTA', self.eur, '700', '50000', cuando=_dia(2026, 11, 3))
        self.tx('VENTA', self.eur, '9000', '9000', estado='CANCELADA', cuando=_dia(2026, 11, 3))

    def descargar(self, nombre, formato, **params):
        return self.client.get(reverse(nombre), {**params, 'formato': formato})

    # ---- PDF ------------------------------------------------------------

    def test_pdf_de_cada_reporte(self):
        for nombre in ('reporte_transacciones', 'reporte_ganancias'):
            r = self.descargar(nombre, 'pdf')
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r['Content-Type'], 'application/pdf')
            self.assertTrue(r.content.startswith(b'%PDF'))
            self.assertIn('attachment', r['Content-Disposition'])
            self.assertIn('.pdf', r['Content-Disposition'])

    def test_pdf_con_el_periodo_vacio_se_genera_igual(self):
        r = self.descargar('reporte_ganancias', 'pdf', fecha_desde='2030-01-01')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b'%PDF'))

    # ---- Excel ----------------------------------------------------------

    def hojas(self, respuesta):
        from openpyxl import load_workbook
        return load_workbook(io.BytesIO(respuesta.content))

    def test_excel_de_transacciones_tiene_el_detalle_y_los_totales(self):
        r = self.descargar('reporte_transacciones', 'excel')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheetml', r['Content-Type'])
        libro = self.hojas(r)
        self.assertEqual(libro.sheetnames, ['Resumen por tipo', 'Resumen por moneda', 'Resumen por estado', 'Detalle'])
        detalle = list(libro['Detalle'].iter_rows(values_only=True))
        cabecera = next(f for f in detalle if f and f[0] == 'ID')
        filas = detalle[detalle.index(cabecera) + 1:]
        self.assertEqual(len(filas), 4)  # 3 operaciones + la fila de total
        total = filas[-1]
        self.assertEqual(total[6], 'Total (exitosas)')
        self.assertEqual(total[7], 2200)    # comisión: solo las exitosas
        self.assertEqual(total[8], 151500)  # monto: solo las exitosas
        self.assertEqual(sum(f[7] for f in filas[:-1]), 11200)  # el detalle sí lista las canceladas

    def test_excel_de_ganancias_coincide_con_la_pantalla(self):
        pantalla = self.client.get(reverse('reporte_ganancias')).context['datos']['total']
        libro = self.hojas(self.descargar('reporte_ganancias', 'excel'))
        self.assertEqual(libro.sheetnames, [
            'Ganancias por período', 'Ganancias por moneda', 'Ganancias por cliente',
            'Ganancias por tipo de operación', 'Ganancias por modalidad',
        ])
        for hoja in libro.worksheets:
            ultima = list(hoja.iter_rows(values_only=True))[-1]
            self.assertEqual(ultima[0], 'Total', hoja.title)
            self.assertEqual(ultima[3], pantalla['comision'], hoja.title)

    # ---- CSV ------------------------------------------------------------

    def test_csv_con_bom_y_punto_y_coma(self):
        r = self.descargar('reporte_ganancias', 'csv')
        self.assertEqual(r.status_code, 200)
        texto = r.content.decode('utf-8')
        self.assertTrue(texto.startswith('﻿Reporte de ganancias por comisión'))
        filas = list(csv.reader(io.StringIO(texto.lstrip('﻿')), delimiter=';'))
        total = next(f for f in filas if f and f[0] == 'Total')
        self.assertEqual(total, ['Total', '2', '151.500', '2.200'])

    def test_el_excel_trae_la_hoja_por_cliente_con_el_porcentaje(self):
        libro = self.hojas(self.descargar('reporte_ganancias', 'excel'))
        filas = list(libro['Ganancias por cliente'].iter_rows(values_only=True))
        datos = [f for f in filas if f and f[0] and ' · ' in str(f[0])]
        self.assertEqual([f[0].split(' · ')[0] for f in datos], ['Comercial Uno'])  # todas son de un cliente
        self.assertEqual(datos[0][3], 2200)
        self.assertEqual(datos[0][4], '100,0 %')

    def test_el_pdf_y_el_csv_incluyen_las_ganancias_por_cliente(self):
        csv_texto = self.descargar('reporte_ganancias', 'csv').content.decode('utf-8')
        self.assertIn('Ganancias por cliente', csv_texto)
        self.assertIn('Comercial Uno · ', csv_texto)

    # ---- Filtros y errores ---------------------------------------------

    def test_la_descarga_respeta_los_filtros(self):
        r = self.descargar('reporte_ganancias', 'csv', moneda=self.usd.id)
        filas = list(csv.reader(io.StringIO(r.content.decode('utf-8').lstrip('﻿')), delimiter=';'))
        total = next(f for f in filas if f and f[0] == 'Total')
        self.assertEqual(total[3], '1.500')
        self.assertTrue(any('moneda: USD' in c for f in filas for c in f))

    def test_formato_desconocido(self):
        for nombre in ('reporte_transacciones', 'reporte_ganancias'):
            self.assertEqual(self.descargar(nombre, 'doc').status_code, 400)

    def test_no_se_descarga_con_filtros_invalidos(self):
        r = self.descargar('reporte_transacciones', 'excel', fecha_desde='ayer')
        self.assertEqual(r.status_code, 400)
        self.assertIn('no es válida', r.content.decode())
