"""apps/caja/fondos.py - envío de efectivo del administrador a la caja del cajero.

La caja no tiene billetes por sí sola. El efectivo llega así:

1. El administrador **envía** fondos a la caja de un cajero (``enviar_fondos``). Queda
   ``ENVIADO``: el dinero está en camino y todavía no cuenta como stock.
2. El cajero **cuenta** los billetes y confirma (``recibir_envio``). Si su caja estaba
   cerrada, confirmar la primera recepción la abre (así empieza el turno). El stock sube
   con lo que contó; si no coincide con lo enviado, la diferencia queda registrada y se
   avisa al administrador, sin bloquear nada.
3. Cuando necesita más efectivo, el cajero **solicita** fondos por moneda
   (``solicitar_fondos``) y el administrador la atiende enviando fondos (paso 1).
   Si el stock de una moneda baja del mínimo configurado, el sistema le avisa al cajero
   (ver ``services._notificar_alertas_nuevas``) para que haga ese pedido.

Todas las funciones son atómicas y bloquean las filas que modifican, igual que el resto
de ``services``.
"""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.divisas.models import Moneda
from apps.notificaciones.models import Notificaciones

from . import services
from .models import (
    Billete, Caja, DetalleEnvioFondos, EnvioFondos, SolicitudFondos,
)

TIPO_SOLICITUD = 'fondos_solicitud'
TIPO_ENVIO = 'fondos_enviados'
TIPO_RECEPCION = 'fondos_recibidos'
TIPO_DIFERENCIA = 'fondos_diferencia'


def _avisar(usuarios, titulo, mensaje, tipo):
    for usuario in usuarios:
        Notificaciones.objects.create(
            usuario=usuario, titulo=titulo, mensaje=mensaje, tipo=tipo,
        )


def _donde(caja):
    return f'Caja #{caja.pk} ({caja.sucursal.nombre}, cajero {caja.cajero.username})'


def caja_del_cajero(usuario):
    """Caja del cajero: la abierta si la hay y, si no, la primera que tiene
    asignada (una caja cerrada también recibe fondos). ``None`` si no tiene."""
    cajas = Caja.objects.filter(cajero=usuario, terminal__isnull=True).select_related('sucursal')
    return cajas.filter(estado='ABIERTA').first() or cajas.order_by('id').first()


def envios_pendientes(caja):
    """Envíos en camino hacia la caja, del más viejo al más nuevo."""
    return list(
        EnvioFondos.objects.filter(caja=caja, estado=EnvioFondos.ENVIADO)
        .select_related('enviado_por', 'solicitud__moneda')
        .prefetch_related('detalles__billete__moneda')
        .order_by('fecha_envio', 'id')
    )


def _monto(valor):
    try:
        monto = Decimal(str(valor).strip().replace(',', '.'))
    except (InvalidOperation, AttributeError):
        raise ValidationError('Ingresá un monto numérico.')
    if not monto.is_finite() or monto <= 0:
        raise ValidationError('El monto tiene que ser mayor a cero.')
    if monto.as_tuple().exponent < -2:
        raise ValidationError('El monto admite hasta 2 decimales.')
    if monto >= Decimal('1e13'):
        raise ValidationError('El monto es demasiado grande.')
    return monto


@transaction.atomic
def solicitar_fondos(caja, usuario, moneda, monto, nota=''):
    """El cajero pide ``monto`` de ``moneda`` para su caja. Avisa a los administradores.
    Una moneda no puede tener dos pedidos pendientes a la vez en la misma caja."""
    caja = Caja.objects.select_for_update(of=('self',)).select_related('sucursal', 'cajero').get(pk=caja.pk)
    if caja.cajero_id != usuario.pk:
        raise ValidationError('Solo el cajero de la caja puede solicitar fondos para ella.')
    if not moneda.estado:
        raise ValidationError('La moneda elegida no está activa.')
    monto = _monto(monto)
    if SolicitudFondos.objects.filter(
        caja=caja, moneda=moneda, estado=SolicitudFondos.PENDIENTE
    ).exists():
        raise ValidationError(
            f'Ya tenés un pedido pendiente de {moneda.codigo}: esperá a que el '
            f'administrador lo atienda o cancelalo antes de hacer otro.'
        )
    solicitud = SolicitudFondos.objects.create(
        caja=caja, moneda=moneda, monto=monto, solicitado_por=usuario,
        nota=(nota or '').strip()[:250],
    )
    _avisar(
        services.administradores(),
        f'Pedido de fondos: {moneda.codigo}',
        f'{_donde(caja)} solicita {services._formato(monto)} {moneda.codigo}.',
        TIPO_SOLICITUD,
    )
    return solicitud


@transaction.atomic
def cancelar_solicitud(solicitud, usuario):
    """El cajero retira un pedido que sigue pendiente."""
    solicitud = SolicitudFondos.objects.select_for_update(of=('self',)).get(pk=solicitud.pk)
    if solicitud.solicitado_por_id != usuario.pk:
        raise ValidationError('Solo quien hizo el pedido puede cancelarlo.')
    if solicitud.estado != SolicitudFondos.PENDIENTE:
        raise ValidationError('El pedido ya no está pendiente.')
    solicitud.estado = SolicitudFondos.CANCELADA
    solicitud.fecha_resolucion = timezone.now()
    solicitud.save(update_fields=['estado', 'fecha_resolucion'])
    return solicitud


@transaction.atomic
def enviar_fondos(caja, administrador, cantidades, solicitud=None, nota=''):
    """El administrador envía efectivo a la caja: ``cantidades`` es
    ``{billete_id: cantidad}``. Si responde a un pedido, ese pedido pasa a
    ``ATENDIDA`` (y los billetes tienen que ser de su moneda). El stock **no** cambia
    hasta que el cajero cuente y confirme. Avisa al cajero."""
    caja = Caja.objects.select_for_update(of=('self',)).select_related('sucursal', 'cajero').get(pk=caja.pk)
    if caja.cajero_id is None:
        raise ValidationError('La caja no tiene un cajero asignado.')

    cantidades = services._normalizar(cantidades, 'el envío')
    if not cantidades:
        raise ValidationError('Indicá al menos un billete para enviar.')
    billetes = {
        b.pk: b for b in
        Billete.objects.filter(pk__in=cantidades, estado=True).select_related('moneda')
    }
    faltantes = set(cantidades) - set(billetes)
    if faltantes:
        raise ValidationError(f'Denominaciones inexistentes o inactivas: {sorted(faltantes)}')

    if solicitud is not None:
        solicitud = SolicitudFondos.objects.select_for_update(of=('self',)).select_related('moneda').get(
            pk=solicitud.pk
        )
        if solicitud.caja_id != caja.pk:
            raise ValidationError('El pedido no es de esta caja.')
        if solicitud.estado != SolicitudFondos.PENDIENTE:
            raise ValidationError('El pedido ya fue atendido o cancelado.')
        ajenos = [b for b in billetes.values() if b.moneda_id != solicitud.moneda_id]
        if ajenos:
            raise ValidationError(
                f'El pedido es de {solicitud.moneda.codigo}: enviá solo billetes de esa moneda.'
            )

    envio = EnvioFondos.objects.create(
        caja=caja, solicitud=solicitud, enviado_por=administrador,
        nota=(nota or '').strip()[:250],
    )
    for billete_id, cantidad in cantidades.items():
        DetalleEnvioFondos.objects.create(
            envio=envio, billete=billetes[billete_id], cantidad_enviada=cantidad,
        )
    if solicitud is not None:
        solicitud.estado = SolicitudFondos.ATENDIDA
        solicitud.fecha_resolucion = timezone.now()
        solicitud.save(update_fields=['estado', 'fecha_resolucion'])

    monedas = ', '.join(sorted({b.moneda.codigo for b in billetes.values()}))
    # El aviso no dice cuánto se envió: el cajero cuenta los billetes sin verlo.
    _avisar(
        [caja.cajero],
        f'Te enviaron fondos: {monedas}',
        'El administrador envió efectivo a tu caja. Contá los billetes y confirmá la '
        'recepción en la sección Fondos'
        + ('' if caja.estado == 'ABIERTA' else ' para abrir tu caja') + '.',
        TIPO_ENVIO,
    )
    return envio


@transaction.atomic
def cancelar_envio(envio, administrador):
    """El administrador anula un envío que el cajero todavía no recibió."""
    envio = EnvioFondos.objects.select_for_update(of=('self',)).select_related(
        'caja__cajero', 'caja__sucursal', 'solicitud'
    ).get(pk=envio.pk)
    if envio.estado != EnvioFondos.ENVIADO:
        raise ValidationError('Solo se puede cancelar un envío que todavía no se recibió.')
    envio.estado = EnvioFondos.CANCELADO
    envio.save(update_fields=['estado'])
    solicitud = envio.solicitud
    if solicitud is not None and solicitud.estado == SolicitudFondos.ATENDIDA:
        # El pedido vuelve a estar pendiente para poder atenderlo de nuevo.
        solicitud.estado = SolicitudFondos.PENDIENTE
        solicitud.fecha_resolucion = None
        solicitud.save(update_fields=['estado', 'fecha_resolucion'])
    _avisar(
        [envio.caja.cajero],
        'Envío de fondos cancelado',
        'El administrador canceló un envío de fondos que tenías pendiente de recibir.',
        TIPO_ENVIO,
    )
    return envio


def _detalle_de_diferencias(detalles):
    partes = []
    for d in detalles:
        if d.diferencia:
            partes.append(
                f'{d.billete.moneda.codigo} {services._formato(d.billete.denominacion)}: '
                f'enviados {d.cantidad_enviada}, contados {d.cantidad_contada} '
                f'({d.diferencia:+d})'
            )
    return '; '.join(partes)


@transaction.atomic
def recibir_envio(envio, usuario, contados):
    """El cajero cuenta los billetes de un envío y confirma la recepción.

    ``contados`` es ``{billete_id: cantidad}``: lo que el cajero contó de cada
    denominación del envío (lo que omite cuenta como 0). Si su caja estaba cerrada,
    se abre: así se inicia el turno. El stock sube con lo **contado**. Una diferencia
    contra lo enviado no impide la recepción: queda registrada en el detalle y se
    avisa a los administradores.
    """
    envio = EnvioFondos.objects.select_for_update(of=('self',)).select_related(
        'caja__cajero', 'caja__sucursal'
    ).get(pk=envio.pk)
    caja = envio.caja
    if caja.cajero_id != usuario.pk:
        raise ValidationError('Este envío no es para tu caja.')
    if envio.estado != EnvioFondos.ENVIADO:
        raise ValidationError('Este envío ya fue recibido o cancelado.')

    contados = services._normalizar(contados, 'lo contado')
    detalles = list(envio.detalles.select_related('billete__moneda'))
    ajenos = set(contados) - {d.billete_id for d in detalles}
    if ajenos:
        raise ValidationError('Contaste una denominación que no venía en este envío.')

    if caja.estado != 'ABIERTA':
        services.abrir_caja(caja, usuario)
    if contados:
        services.registrar_movimientos_billetes(caja, usuario, None, contados, None)

    for d in detalles:
        d.cantidad_contada = contados.get(d.billete_id, 0)
        d.save(update_fields=['cantidad_contada'])
    envio.estado = EnvioFondos.RECIBIDO
    envio.recibido_por = usuario
    envio.fecha_recepcion = timezone.now()
    envio.save(update_fields=['estado', 'recibido_por', 'fecha_recepcion'])

    diferencias = _detalle_de_diferencias(detalles)
    if diferencias:
        _avisar(
            services.administradores(),
            f'Diferencia al contar fondos (envío #{envio.pk})',
            f'{_donde(caja)} contó distinto de lo enviado. {diferencias}.',
            TIPO_DIFERENCIA,
        )
    else:
        _avisar(
            services.administradores(),
            f'Fondos recibidos (envío #{envio.pk})',
            f'{_donde(caja)} confirmó la recepción: lo contado coincide con lo enviado.',
            TIPO_RECEPCION,
        )
    return envio
