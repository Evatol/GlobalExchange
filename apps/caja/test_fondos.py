"""Pruebas del envío de fondos del administrador al cajero.

La caja nace cerrada y sin billetes: el administrador envía efectivo, el cajero lo cuenta
y al confirmar la recepción se abre la caja y entra el stock (con lo que contó, dejando
constancia de cualquier diferencia). El cajero pide más fondos por moneda, y el aviso de
stock bajo le llega a él.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.divisas.models import Moneda
from apps.notificaciones.models import Notificaciones

from . import fondos, services
from .models import (
    AsignacionCajero, Billete, Caja, DetalleEnvioFondos, EnvioFondos, LimiteStock,
    MovimientoBillete, SolicitudFondos, StockBillete, Sucursal,
)
from .test_sucursales import _cajero, _login_con_rol, _usuario_negocio

User = get_user_model()


class BaseFondosTests(TestCase):
    """Un administrador, un cajero con su caja cerrada y vacía, y dos monedas."""

    def setUp(self):
        self.usd = Moneda.objects.create(codigo='USD', nombre='Dólar', simbolo='$')
        self.eur = Moneda.objects.create(codigo='EUR', nombre='Euro', simbolo='€')
        self.b100 = Billete.objects.create(moneda=self.usd, denominacion=Decimal('100'))
        self.b50 = Billete.objects.create(moneda=self.usd, denominacion=Decimal('50'))
        self.e20 = Billete.objects.create(moneda=self.eur, denominacion=Decimal('20'))
        self.sucursal = Sucursal.objects.create(nombre='Central', direccion='Asunción')

        self.login_admin = _login_con_rol('admin1', 'administrador')
        self.admin = _usuario_negocio('admin1')
        self.cajero = _cajero('caj1')
        self.login_cajero = User.objects.get(username='caj1')
        AsignacionCajero.objects.create(sucursal=self.sucursal, usuario=self.cajero)
        self.caja = Caja.objects.create(
            sucursal=self.sucursal, cajero=self.cajero, saldo_inicial=0, saldo_actual=0
        )

    def stock(self, billete, caja=None):
        fila = StockBillete.objects.filter(caja=caja or self.caja, billete=billete).first()
        return fila.cantidad if fila else 0

    def enviar(self, **cantidades):
        """Envía ``{b100: n, ...}`` por nombre de atributo (b100, b50, e20)."""
        return fondos.enviar_fondos(
            self.caja, self.admin, {getattr(self, k).id: n for k, n in cantidades.items()}
        )

    def contar(self, envio, **cantidades):
        return fondos.recibir_envio(
            envio, self.cajero, {getattr(self, k).id: n for k, n in cantidades.items()}
        )


class LaCajaNaceVaciaTests(BaseFondosTests):
    def test_la_caja_nueva_esta_cerrada_y_sin_billetes(self):
        self.assertEqual(self.caja.estado, 'CERRADA')
        self.assertFalse(StockBillete.objects.filter(caja=self.caja).exists())

    def test_sin_fondos_no_se_puede_operar(self):
        with self.assertRaises(ValidationError):
            services.registrar_movimientos_billetes(self.caja, self.cajero, None, {self.b100.id: 1}, None)


class EnviarFondosTests(BaseFondosTests):
    def test_el_envio_queda_en_camino_y_no_toca_el_stock(self):
        envio = self.enviar(b100=5, b50=10)
        self.assertEqual(envio.estado, EnvioFondos.ENVIADO)
        self.assertEqual(envio.enviado_por, self.admin)
        self.assertEqual({d.billete_id: d.cantidad_enviada for d in envio.detalles.all()},
                         {self.b100.id: 5, self.b50.id: 10})
        self.assertEqual(envio.total_enviado, {'USD': Decimal('1000')})
        self.assertFalse(StockBillete.objects.filter(caja=self.caja).exists())
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'CERRADA')

    def test_avisa_al_cajero_sin_decirle_cuanto(self):
        self.enviar(b100=5)
        aviso = Notificaciones.objects.get(usuario=self.cajero, tipo=fondos.TIPO_ENVIO)
        self.assertIn('USD', aviso.titulo)
        self.assertNotIn('500', aviso.mensaje)
        self.assertIn('abrir tu caja', aviso.mensaje)

    def test_rechaza_un_envio_vacio_o_con_negativos(self):
        for cantidades in ({}, {self.b100.id: 0}):
            with self.assertRaises(ValidationError):
                fondos.enviar_fondos(self.caja, self.admin, cantidades)
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(self.caja, self.admin, {self.b100.id: -1})
        self.assertFalse(EnvioFondos.objects.exists())

    def test_rechaza_denominaciones_inactivas_o_inexistentes(self):
        self.b50.desactivar()
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(self.caja, self.admin, {self.b50.id: 1})
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(self.caja, self.admin, {99999: 1})

    def test_rechaza_una_caja_sin_cajero(self):
        sin_cajero = Caja.objects.create(sucursal=self.sucursal, saldo_inicial=0, saldo_actual=0)
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(sin_cajero, self.admin, {self.b100.id: 1})

    def test_se_puede_cancelar_mientras_no_se_recibe(self):
        envio = self.enviar(b100=5)
        fondos.cancelar_envio(envio, self.admin)
        envio.refresh_from_db()
        self.assertEqual(envio.estado, EnvioFondos.CANCELADO)
        with self.assertRaises(ValidationError):  # ya no se puede recibir
            self.contar(envio, b100=5)

    def test_un_envio_recibido_no_se_cancela(self):
        envio = self.enviar(b100=5)
        self.contar(envio, b100=5)
        with self.assertRaises(ValidationError):
            fondos.cancelar_envio(envio, self.admin)


class RecibirFondosTests(BaseFondosTests):
    def test_contar_y_confirmar_abre_la_caja_y_entra_el_stock(self):
        envio = self.enviar(b100=5, b50=10)
        self.contar(envio, b100=5, b50=10)

        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'ABIERTA')
        self.assertIsNotNone(self.caja.fecha_apertura)
        self.assertEqual((self.stock(self.b100), self.stock(self.b50)), (5, 10))
        envio.refresh_from_db()
        self.assertEqual(envio.estado, EnvioFondos.RECIBIDO)
        self.assertEqual(envio.recibido_por, self.cajero)
        self.assertIsNotNone(envio.fecha_recepcion)
        self.assertFalse(envio.con_diferencia)
        # queda el movimiento de entrada de cada denominación, sin operación asociada
        self.assertEqual(
            MovimientoBillete.objects.filter(
                caja=self.caja, tipo='ENTRADA', transaccion__isnull=True, usuario=self.cajero
            ).count(), 2,
        )

    def test_avisa_al_administrador_que_coincide(self):
        self.contar(self.enviar(b100=5), b100=5)
        aviso = Notificaciones.objects.get(usuario=self.admin, tipo=fondos.TIPO_RECEPCION)
        self.assertIn('coincide', aviso.mensaje)
        self.assertFalse(Notificaciones.objects.filter(tipo=fondos.TIPO_DIFERENCIA).exists())

    def test_una_diferencia_se_registra_y_el_stock_queda_con_lo_contado(self):
        envio = self.enviar(b100=5, b50=10)
        self.contar(envio, b100=4, b50=10)  # faltó un billete de 100

        envio.refresh_from_db()
        self.assertEqual(envio.estado, EnvioFondos.RECIBIDO)  # no se bloquea la recepción
        self.assertTrue(envio.con_diferencia)
        detalle = DetalleEnvioFondos.objects.get(envio=envio, billete=self.b100)
        self.assertEqual((detalle.cantidad_enviada, detalle.cantidad_contada, detalle.diferencia), (5, 4, -1))
        self.assertEqual(DetalleEnvioFondos.objects.get(envio=envio, billete=self.b50).diferencia, 0)
        self.assertEqual(envio.total_enviado, {'USD': Decimal('1000')})
        self.assertEqual(envio.total_contado, {'USD': Decimal('900')})
        self.assertEqual(self.stock(self.b100), 4)  # entra lo contado, no lo enviado
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'ABIERTA')

    def test_la_diferencia_avisa_al_administrador_con_el_detalle(self):
        self.contar(self.enviar(b100=5, b50=10), b100=4, b50=10)
        aviso = Notificaciones.objects.get(usuario=self.admin, tipo=fondos.TIPO_DIFERENCIA)
        self.assertIn('enviados 5, contados 4 (-1)', aviso.mensaje)
        self.assertIn('caj1', aviso.mensaje)
        self.assertNotIn('50:', aviso.mensaje)  # lo que coincide no se menciona

    def test_lo_que_no_se_cuenta_vale_cero(self):
        envio = self.enviar(b100=5, b50=10)
        self.contar(envio, b100=5)  # no cuenta los de 50
        self.assertEqual(self.stock(self.b50), 0)
        self.assertTrue(envio.__class__.objects.get(pk=envio.pk).con_diferencia)

    def test_contar_todo_en_cero_abre_la_caja_vacia_y_deja_constancia(self):
        envio = self.enviar(b100=5)
        self.contar(envio)
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'ABIERTA')
        self.assertEqual(self.stock(self.b100), 0)
        self.assertTrue(EnvioFondos.objects.get(pk=envio.pk).con_diferencia)

    def test_con_la_caja_abierta_suma_al_stock_sin_reabrirla(self):
        self.contar(self.enviar(b100=5), b100=5)
        self.caja.refresh_from_db()
        apertura = self.caja.fecha_apertura

        self.contar(self.enviar(b100=3, b50=2), b100=3, b50=2)
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.fecha_apertura, apertura)
        self.assertEqual((self.stock(self.b100), self.stock(self.b50)), (8, 2))

    def test_solo_el_cajero_de_la_caja_recibe(self):
        envio = self.enviar(b100=5)
        otro = _cajero('caj2')
        with self.assertRaises(ValidationError):
            fondos.recibir_envio(envio, otro, {self.b100.id: 5})
        self.assertFalse(StockBillete.objects.filter(caja=self.caja).exists())

    def test_un_envio_se_recibe_una_sola_vez(self):
        envio = self.enviar(b100=5)
        self.contar(envio, b100=5)
        with self.assertRaises(ValidationError):
            self.contar(envio, b100=5)
        self.assertEqual(self.stock(self.b100), 5)

    def test_no_se_puede_contar_una_denominacion_que_no_venia(self):
        envio = self.enviar(b100=5)
        with self.assertRaises(ValidationError):
            self.contar(envio, b50=3)
        envio.refresh_from_db()
        self.assertEqual(envio.estado, EnvioFondos.ENVIADO)  # todo o nada
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'CERRADA')

    def test_cantidades_invalidas_no_dejan_nada_guardado(self):
        envio = self.enviar(b100=5)
        with self.assertRaises(ValidationError):
            fondos.recibir_envio(envio, self.cajero, {self.b100.id: -2})
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'CERRADA')

    def test_la_caja_recibida_ya_puede_operar_y_cerrarse(self):
        self.contar(self.enviar(b100=5), b100=5)
        services.registrar_movimientos_billetes(self.caja, self.cajero, None, None, {self.b100.id: 1})
        self.assertEqual(self.stock(self.b100), 4)
        cierre = services.cerrar_caja(self.caja, self.cajero)
        self.assertEqual(cierre.detalles.get().saldo_final, Decimal('400'))


class SolicitarFondosTests(BaseFondosTests):
    def test_el_cajero_pide_por_moneda_y_se_avisa_al_administrador(self):
        solicitud = fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500', 'turno tarde')
        self.assertEqual(solicitud.estado, SolicitudFondos.PENDIENTE)
        self.assertEqual((solicitud.monto, solicitud.moneda, solicitud.solicitado_por),
                         (Decimal('500'), self.usd, self.cajero))
        aviso = Notificaciones.objects.get(usuario=self.admin, tipo=fondos.TIPO_SOLICITUD)
        self.assertIn('500 USD', aviso.mensaje)
        self.assertIn('caj1', aviso.mensaje)

    def test_puede_pedir_con_la_caja_cerrada_para_poder_abrirla(self):
        self.assertEqual(self.caja.estado, 'CERRADA')
        fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '1000')
        self.assertEqual(SolicitudFondos.objects.count(), 1)

    def test_montos_invalidos(self):
        for monto in ('0', '-5', 'abc', '', '1.234', '99999999999999'):
            with self.assertRaises(ValidationError, msg=monto):
                fondos.solicitar_fondos(self.caja, self.cajero, self.usd, monto)
        self.assertFalse(SolicitudFondos.objects.exists())

    def test_acepta_coma_decimal(self):
        self.assertEqual(
            fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '12,50').monto, Decimal('12.50')
        )

    def test_no_se_repite_un_pedido_pendiente_de_la_misma_moneda(self):
        fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')
        with self.assertRaises(ValidationError):
            fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '700')
        fondos.solicitar_fondos(self.caja, self.cajero, self.eur, '300')  # otra moneda sí
        self.assertEqual(SolicitudFondos.objects.count(), 2)

    def test_solo_el_cajero_de_la_caja_y_con_moneda_activa(self):
        with self.assertRaises(ValidationError):
            fondos.solicitar_fondos(self.caja, _cajero('caj2'), self.usd, '500')
        self.eur.estado = False
        self.eur.save()
        with self.assertRaises(ValidationError):
            fondos.solicitar_fondos(self.caja, self.cajero, self.eur, '500')

    def test_el_cajero_cancela_su_pedido(self):
        solicitud = fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')
        fondos.cancelar_solicitud(solicitud, self.cajero)
        solicitud.refresh_from_db()
        self.assertEqual(solicitud.estado, SolicitudFondos.CANCELADA)
        with self.assertRaises(ValidationError):
            fondos.cancelar_solicitud(solicitud, self.cajero)
        fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')  # ya puede pedir de nuevo

    def test_nadie_mas_cancela_un_pedido_ajeno(self):
        solicitud = fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')
        with self.assertRaises(ValidationError):
            fondos.cancelar_solicitud(solicitud, _cajero('caj2'))


class AtenderUnPedidoTests(BaseFondosTests):
    def setUp(self):
        super().setUp()
        self.solicitud = fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')

    def test_enviar_para_un_pedido_lo_marca_atendido(self):
        envio = fondos.enviar_fondos(
            self.caja, self.admin, {self.b100.id: 4, self.b50.id: 2}, solicitud=self.solicitud
        )
        self.solicitud.refresh_from_db()
        self.assertEqual(self.solicitud.estado, SolicitudFondos.ATENDIDA)
        self.assertIsNotNone(self.solicitud.fecha_resolucion)
        self.assertEqual(envio.solicitud, self.solicitud)

    def test_el_pedido_solo_se_cubre_con_billetes_de_su_moneda(self):
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(self.caja, self.admin, {self.e20.id: 5}, solicitud=self.solicitud)
        self.solicitud.refresh_from_db()
        self.assertEqual(self.solicitud.estado, SolicitudFondos.PENDIENTE)
        self.assertFalse(EnvioFondos.objects.exists())

    def test_un_pedido_atendido_o_cancelado_no_se_atiende_otra_vez(self):
        fondos.enviar_fondos(self.caja, self.admin, {self.b100.id: 5}, solicitud=self.solicitud)
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(self.caja, self.admin, {self.b100.id: 5}, solicitud=self.solicitud)

    def test_un_pedido_de_otra_caja_no_se_atiende_aca(self):
        otro = _cajero('caj2')
        AsignacionCajero.objects.create(sucursal=self.sucursal, usuario=otro)
        otra_caja = Caja.objects.create(sucursal=self.sucursal, cajero=otro, saldo_inicial=0, saldo_actual=0)
        with self.assertRaises(ValidationError):
            fondos.enviar_fondos(otra_caja, self.admin, {self.b100.id: 5}, solicitud=self.solicitud)

    def test_cancelar_el_envio_devuelve_el_pedido_a_pendiente(self):
        envio = fondos.enviar_fondos(self.caja, self.admin, {self.b100.id: 5}, solicitud=self.solicitud)
        fondos.cancelar_envio(envio, self.admin)
        self.solicitud.refresh_from_db()
        self.assertEqual(self.solicitud.estado, SolicitudFondos.PENDIENTE)

    def test_el_ciclo_completo_pedido_envio_y_recepcion(self):
        self.contar(self.enviar(b100=10), b100=10)  # turno empezado con 1000 USD
        services.registrar_movimientos_billetes(self.caja, self.cajero, None, None, {self.b100.id: 9})
        envio = fondos.enviar_fondos(
            self.caja, self.admin, {self.b100.id: 5}, solicitud=self.solicitud
        )
        self.assertEqual(self.stock(self.b100), 1)  # en camino: todavía no cuenta
        self.contar(envio, b100=5)
        self.assertEqual(self.stock(self.b100), 6)


class AvisoDeStockBajoTests(BaseFondosTests):
    def test_el_umbral_le_avisa_al_cajero_que_pida_fondos(self):
        LimiteStock.objects.create(moneda=self.usd, minimo=Decimal('300'), maximo=None)
        self.contar(self.enviar(b100=5), b100=5)  # 500 USD: sobre el mínimo
        self.assertFalse(Notificaciones.objects.filter(tipo='stock_billetes').exists())

        services.registrar_movimientos_billetes(self.caja, self.cajero, None, None, {self.b100.id: 3})
        # 200 USD: bajo el mínimo
        al_cajero = Notificaciones.objects.get(usuario=self.cajero, tipo='stock_billetes')
        self.assertIn('Solicitá más fondos', al_cajero.mensaje)
        al_admin = Notificaciones.objects.get(usuario=self.admin, tipo='stock_billetes')
        self.assertNotIn('Solicitá más fondos', al_admin.mensaje)
        self.assertIn('Stock de billetes bajo', al_cajero.titulo)


class PantallasDelAdministradorTests(BaseFondosTests):
    def test_solo_el_administrador_entra(self):
        urls = [
            reverse('gestion_fondos'),
            reverse('caja_enviar_fondos', args=[self.caja.id]),
        ]
        for login in (self.login_cajero, _login_con_rol('ana1', 'analista'), _login_con_rol('cli1', 'usuario')):
            self.client.force_login(login)
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 403, (login.username, url))
            r = self.client.post(reverse('envio_cancelar', args=[1]))
            self.assertEqual(r.status_code, 403)

    def test_la_bandeja_muestra_pedidos_envios_e_historial(self):
        fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')
        en_camino = self.enviar(b100=2)
        self.contar(self.enviar(b50=4), b50=3)  # con diferencia
        self.client.force_login(self.login_admin)
        r = self.client.get(reverse('gestion_fondos'))
        self.assertContains(r, '500 USD')
        self.assertContains(r, reverse('envio_cancelar', args=[en_camino.id]))
        self.assertContains(r, 'con diferencia')
        self.assertContains(r, 'contó 3 (-1)')

    def test_envia_fondos_desde_el_formulario(self):
        self.client.force_login(self.login_admin)
        r = self.client.get(reverse('caja_enviar_fondos', args=[self.caja.id]))
        self.assertContains(r, f'name="envio_{self.b100.id}"')
        self.assertContains(r, f'name="envio_{self.e20.id}"')

        r = self.client.post(
            reverse('caja_enviar_fondos', args=[self.caja.id]),
            {f'envio_{self.b100.id}': '3', f'envio_{self.b50.id}': '', f'envio_{self.e20.id}': '0',
             'nota': 'turno mañana'},
        )
        self.assertRedirects(r, reverse('gestion_fondos'))
        envio = EnvioFondos.objects.get()
        self.assertEqual(envio.nota, 'turno mañana')
        self.assertEqual(envio.enviado_por, self.admin)
        self.assertEqual([(d.billete, d.cantidad_enviada) for d in envio.detalles.all()], [(self.b100, 3)])
        self.assertFalse(StockBillete.objects.filter(caja=self.caja).exists())

    def test_formulario_vacio_o_con_texto_muestra_el_error(self):
        self.client.force_login(self.login_admin)
        r = self.client.post(reverse('caja_enviar_fondos', args=[self.caja.id]), {f'envio_{self.b100.id}': '0'})
        self.assertContains(r, 'al menos un billete')
        r = self.client.post(reverse('caja_enviar_fondos', args=[self.caja.id]), {f'envio_{self.b100.id}': 'abc'})
        self.assertContains(r, 'números enteros')
        self.assertFalse(EnvioFondos.objects.exists())

    def test_atender_un_pedido_ofrece_solo_la_moneda_pedida(self):
        solicitud = fondos.solicitar_fondos(self.caja, self.cajero, self.eur, '200')
        self.client.force_login(self.login_admin)
        url = reverse('caja_enviar_fondos', args=[self.caja.id]) + f'?solicitud={solicitud.id}'
        r = self.client.get(url)
        self.assertContains(r, f'name="envio_{self.e20.id}"')
        self.assertNotContains(r, f'name="envio_{self.b100.id}"')

        r = self.client.post(url, {'solicitud': solicitud.id, f'envio_{self.e20.id}': '10'})
        self.assertRedirects(r, reverse('gestion_fondos'))
        solicitud.refresh_from_db()
        self.assertEqual(solicitud.estado, SolicitudFondos.ATENDIDA)

    def test_cancela_un_envio_desde_la_bandeja(self):
        envio = self.enviar(b100=2)
        self.client.force_login(self.login_admin)
        r = self.client.post(reverse('envio_cancelar', args=[envio.id]))
        self.assertRedirects(r, reverse('gestion_fondos'))
        envio.refresh_from_db()
        self.assertEqual(envio.estado, EnvioFondos.CANCELADO)

    def test_la_lista_de_cajas_ofrece_enviar_fondos_y_no_abrir(self):
        self.client.force_login(self.login_admin)
        r = self.client.get(reverse('gestion_cajas'))
        self.assertContains(r, reverse('caja_enviar_fondos', args=[self.caja.id]))
        self.assertNotContains(r, '>Abrir<')


class PantallasDelCajeroTests(BaseFondosTests):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.login_cajero)
        self.url = reverse('mis_fondos')

    def test_solo_el_cajero_entra(self):
        self.client.force_login(self.login_admin)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(_login_con_rol('cli1', 'usuario'))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_sin_fondos_la_caja_esta_cerrada_y_se_lo_dice(self):
        r = self.client.get(self.url)
        self.assertContains(r, 'No tenés fondos pendientes de contar')
        r = self.client.get(reverse('mi_caja'))
        self.assertContains(r, 'No tenés una caja abierta')
        self.assertContains(r, self.url)
        r = self.client.get(reverse('mostrador'))
        self.assertContains(r, 'No tenés una caja abierta')

    def test_el_cajero_cuenta_sin_ver_cuanto_le_mandaron(self):
        self.enviar(b100=37, b50=11)
        r = self.client.get(self.url)
        self.assertContains(r, f'name="contado_{self.b100.id}"')
        self.assertContains(r, 'Confirmar recepción y abrir mi caja')
        self.assertNotContains(r, '37')
        self.assertNotContains(r, 'value="37"')

    def test_confirmar_la_recepcion_abre_la_caja(self):
        envio = self.enviar(b100=5)
        r = self.client.post(self.url, {'accion': 'recibir', 'envio': envio.id, f'contado_{self.b100.id}': '5'})
        self.assertRedirects(r, self.url)
        self.caja.refresh_from_db()
        self.assertEqual(self.caja.estado, 'ABIERTA')
        self.assertEqual(self.stock(self.b100), 5)
        r = self.client.get(reverse('mi_caja'))
        self.assertContains(r, 'Abierta')

    def test_la_diferencia_se_avisa_al_cajero_y_queda_registrada(self):
        envio = self.enviar(b100=5)
        r = self.client.post(
            self.url, {'accion': 'recibir', 'envio': envio.id, f'contado_{self.b100.id}': '4'}, follow=True
        )
        self.assertContains(r, 'con diferencia')
        self.assertEqual(self.stock(self.b100), 4)
        self.assertTrue(EnvioFondos.objects.get(pk=envio.pk).con_diferencia)

    def test_texto_en_lo_contado_no_guarda_nada(self):
        envio = self.enviar(b100=5)
        r = self.client.post(self.url, {'accion': 'recibir', 'envio': envio.id, f'contado_{self.b100.id}': 'xx'})
        self.assertContains(r, 'números enteros')
        self.assertEqual(EnvioFondos.objects.get(pk=envio.pk).estado, EnvioFondos.ENVIADO)

    def test_no_recibe_el_envio_de_otro_cajero(self):
        otro = _cajero('caj2')
        AsignacionCajero.objects.create(sucursal=self.sucursal, usuario=otro)
        otra_caja = Caja.objects.create(sucursal=self.sucursal, cajero=otro, saldo_inicial=0, saldo_actual=0)
        envio = fondos.enviar_fondos(otra_caja, self.admin, {self.b100.id: 5})
        r = self.client.post(self.url, {'accion': 'recibir', 'envio': envio.id, f'contado_{self.b100.id}': '5'})
        self.assertContains(r, 'No se encontró el envío')
        self.assertEqual(EnvioFondos.objects.get(pk=envio.pk).estado, EnvioFondos.ENVIADO)

    def test_solicita_fondos_y_los_ve_en_su_lista(self):
        r = self.client.post(self.url, {'accion': 'solicitar', 'moneda': self.usd.id, 'monto': '500', 'nota': ''})
        self.assertRedirects(r, self.url)
        solicitud = SolicitudFondos.objects.get()
        self.assertEqual((solicitud.caja, solicitud.monto), (self.caja, Decimal('500')))
        r = self.client.get(self.url)
        self.assertContains(r, 'esperando al administrador')

    def test_pedido_invalido_muestra_el_error(self):
        r = self.client.post(self.url, {'accion': 'solicitar', 'moneda': self.usd.id, 'monto': '0'})
        self.assertContains(r, 'mayor a cero')
        r = self.client.post(self.url, {'accion': 'solicitar', 'moneda': '999', 'monto': '5'})
        self.assertContains(r, 'moneda válida')
        self.assertFalse(SolicitudFondos.objects.exists())

    def test_cancela_su_pedido(self):
        solicitud = fondos.solicitar_fondos(self.caja, self.cajero, self.usd, '500')
        r = self.client.post(self.url, {'accion': 'cancelar', 'solicitud': solicitud.id})
        self.assertRedirects(r, self.url)
        solicitud.refresh_from_db()
        self.assertEqual(solicitud.estado, SolicitudFondos.CANCELADA)

    def test_con_el_stock_bajo_la_alerta_ofrece_pedir_fondos(self):
        LimiteStock.objects.create(moneda=self.usd, minimo=Decimal('300'), maximo=None)
        self.contar(self.enviar(b100=2), b100=2)  # 200 USD: bajo el mínimo
        r = self.client.get(reverse('mi_caja'))
        self.assertContains(r, 'Solicitar fondos')
        r = self.client.get(self.url)
        self.assertContains(r, 'Stock bajo de USD')
