"""Carga un histórico de operaciones de demostración para los reportes y el tablero.

Con las pocas operaciones de ``seed_datos_demo`` un reporte de ganancias o un gráfico se ve
vacío. Este comando agrega unas 90 operaciones repartidas en los últimos ~75 días, con
distintos tipos, monedas, clientes, modalidades y estados (exitosas, canceladas, fallidas y
alguna anulada), con la comisión que le corresponde a cada cliente.

Son **datos de demostración**: se crean directamente, sin pasar por el banco, la caja ni la
facturación (no mueven saldos ni stock). Se reconocen por una marca en la observación, y el
comando es **idempotente**: si ya están cargadas no hace nada.

Uso::

    python manage.py seed_datos_demo      # antes: monedas, cotizaciones y clientes
    python manage.py seed_reportes_demo
    python manage.py seed_reportes_demo --cantidad 150 --dias 120
"""
import random
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.divisas.models import Moneda, TasaCambio
from apps.transacciones.models import MetodoPago, Transaccion
from apps.usuarios.models import Cliente, Usuario

MARCA = 'Histórico de demostración (seed_reportes_demo)'
MONEDAS = ('USD', 'EUR', 'BRL')
# Rango de cantidad por moneda (en la propia moneda).
RANGO_CANTIDAD = {'USD': (20, 900), 'EUR': (20, 600), 'BRL': (100, 3000)}
TIPOS = (('COMPRA', 45), ('VENTA', 40), ('CAMBIO', 15))
MODALIDADES = (('DIGITAL', 50), ('PRESENCIAL', 30), ('TERMINAL', 20))
ESTADOS = (('EXITOSA', 80), ('CANCELADA', 9), ('FALLIDA', 8), ('ANULADA', 3))


def _elegir(azar, opciones):
    valores, pesos = zip(*opciones)
    return azar.choices(valores, weights=pesos)[0]


class Command(BaseCommand):
    help = 'Carga un histórico de operaciones de demostración para los reportes. Idempotente.'

    def add_arguments(self, parser):
        parser.add_argument('--cantidad', type=int, default=90, help='operaciones a crear (90)')
        parser.add_argument('--dias', type=int, default=75, help='días hacia atrás que abarcan (75)')

    @transaction.atomic
    def handle(self, *args, **opciones):
        if Transaccion.objects.filter(observacion=MARCA).exists():
            self.stdout.write('El histórico de demostración ya estaba cargado: no se toca.')
            return
        cantidad, dias = opciones['cantidad'], opciones['dias']
        if cantidad < 1 or dias < 1:
            raise CommandError('--cantidad y --dias tienen que ser mayores a cero.')

        tasas = {t.moneda.codigo: t for t in TasaCambio.objects.vigentes() if t.moneda.codigo in MONEDAS}
        clientes = list(Cliente.objects.filter(nombre__in=['Comercial Uno', 'Comercial Dos', 'Importadora Tres']))
        efectivo = MetodoPago.objects.filter(tipo=MetodoPago.TIPO_EFECTIVO).first()
        usuario = Usuario.objects.filter(username='cliente_demo').first()
        if len(tasas) < len(MONEDAS) or not clientes or efectivo is None or usuario is None:
            raise CommandError(
                'Faltan las monedas con cotización, los clientes o el usuario de la demostración: '
                'corré primero "python manage.py seed_datos_demo".'
            )

        azar = random.Random(2026)  # mismo histórico en cada instalación
        ahora = timezone.now()
        creadas = 0
        for _ in range(cantidad):
            tipo = _elegir(azar, TIPOS)
            moneda_codigo = azar.choices(MONEDAS, weights=(50, 30, 20))[0]
            bajo, alto = RANGO_CANTIDAD[moneda_codigo]
            cliente = azar.choice(clientes)
            modalidad = _elegir(azar, MODALIDADES)
            estado = _elegir(azar, ESTADOS)
            if estado == 'ANULADA' and modalidad == 'DIGITAL':
                estado = 'CANCELADA'  # solo el efectivo en caja/terminal se anula

            tasa = tasas[moneda_codigo]
            variacion = Decimal(str(round(azar.uniform(0.985, 1.015), 4)))  # cotización del día
            if tipo == 'CAMBIO':
                destino = tasas[azar.choice([c for c in MONEDAS if c != moneda_codigo])]
                tasa_cambio = (tasa.tasa_para('VENTA') * variacion).quantize(Decimal('0.000001'))
                tasa_destino = (destino.tasa_para('COMPRA') * variacion).quantize(Decimal('0.000001'))
            else:
                destino, tasa_destino = None, None
                tasa_cambio = (tasa.tasa_para(tipo) * variacion).quantize(Decimal('0.000001'))

            operacion = Transaccion(
                usuario=usuario, cliente=cliente, moneda=tasa.moneda, metodo_pago=efectivo,
                tipo=tipo, cantidad=Decimal(azar.randint(bajo, alto)), tasa_cambio=tasa_cambio,
                moneda_destino=destino.moneda if destino else None,
                tasa_cambio_destino=tasa_destino, estado=estado, modalidad=modalidad,
                observacion=MARCA,
            )
            operacion.calcular_tasas_y_comisiones()
            operacion.save()
            # Más operaciones recientes que viejas, en horario de atención.
            atras = int(dias * azar.random() ** 1.6)
            cuando = (ahora - timedelta(days=atras)).replace(
                hour=azar.randint(8, 18), minute=azar.randint(0, 59), second=0, microsecond=0
            )
            if cuando > ahora:
                cuando -= timedelta(days=1)
            Transaccion.objects.filter(pk=operacion.pk).update(fecha_hora=cuando)
            creadas += 1

        exitosas = Transaccion.objects.filter(observacion=MARCA, estado='EXITOSA').count()
        self.stdout.write(self.style.SUCCESS(
            f'Histórico de demostración cargado: {creadas} operaciones ({exitosas} exitosas) '
            f'en los últimos {dias} días.'
        ))
