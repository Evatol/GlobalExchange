"""apps/reportes/services.py - consultas y cálculos de los reportes.

Un solo lugar donde se decide qué cuenta y cómo, para que el reporte de transacciones, el
de ganancias y (más adelante) el tablero muestren siempre los mismos números.

Reglas:

* La **ganancia** de la casa es la **comisión** que cobra en cada operación
  (``Transaccion.monto_comision``, ya en guaraníes). Solo cuentan las operaciones
  ``EXITOSA``: una cancelada, fallida, pendiente o **anulada** no deja ganancia (la
  anulación revierte la operación, y su comisión con ella).
* En un ``CAMBIO`` la operación se imputa a la moneda que entrega el cliente
  (``Transaccion.moneda``); la de destino solo participa del filtro por moneda.
* Los importes (``monto_total``, ``monto_comision``) están en guaraníes. Las cantidades
  (``cantidad``) están en la moneda de cada operación y por eso nunca se suman entre monedas.
* Las fechas son las del sistema (UTC), igual que el historial de transacciones.
"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth, TruncWeek

from apps.divisas.models import Moneda
from apps.transacciones.models import Transaccion
from apps.usuarios.models import Cliente

CERO = Decimal('0')
ESTADO_QUE_GANA = 'EXITOSA'

MODALIDADES = [
    ('DIGITAL', 'Digital (web)'),
    ('PRESENCIAL', 'Presencial (cajero)'),
    ('TERMINAL', 'Terminal de autoservicio'),
]

AGRUPACIONES = [
    ('dia', 'Por día'),
    ('semana', 'Por semana'),
    ('mes', 'Por mes'),
]
_TRUNC = {'dia': TruncDate, 'semana': TruncWeek, 'mes': TruncMonth}


@dataclass
class Filtros:
    """Filtros de un reporte, ya validados. Un campo vacío (``None``) no filtra."""

    desde: date | None = None
    hasta: date | None = None
    tipo: str = ''
    moneda_id: int | None = None
    estado: str = ''
    modalidad: str = ''
    cliente_id: int | None = None

    def descripcion(self):
        """Texto legible de los filtros aplicados, para el encabezado de las exportaciones."""
        partes = []
        if self.desde:
            partes.append(f'desde {self.desde:%d/%m/%Y}')
        if self.hasta:
            partes.append(f'hasta {self.hasta:%d/%m/%Y}')
        if self.tipo:
            partes.append(f'tipo: {dict(Transaccion.TIPOS).get(self.tipo, self.tipo)}')
        if self.moneda_id:
            moneda = Moneda.objects.filter(pk=self.moneda_id).first()
            partes.append(f'moneda: {moneda.codigo if moneda else self.moneda_id}')
        if self.cliente_id:
            cliente = Cliente.objects.filter(pk=self.cliente_id).first()
            partes.append(f'cliente: {cliente.nombre if cliente else self.cliente_id}')
        if self.estado:
            partes.append(f'estado: {dict(Transaccion.ESTADOS).get(self.estado, self.estado)}')
        if self.modalidad:
            partes.append(f'modalidad: {dict(MODALIDADES).get(self.modalidad, self.modalidad)}')
        return ', '.join(partes) if partes else 'sin filtros (todo el período)'


def _fecha(texto, nombre, errores):
    texto = (texto or '').strip()
    if not texto:
        return None
    try:
        return datetime.strptime(texto, '%Y-%m-%d').date()
    except ValueError:
        errores.append(f'La fecha "{nombre}" no es válida (usá el formato AAAA-MM-DD).')
        return None


def _opcion(valor, validas, nombre, errores):
    valor = (valor or '').strip()
    if valor and valor not in dict(validas):
        errores.append(f'El valor de "{nombre}" no es válido.')
        return ''
    return valor


def _entero(texto, mensaje, errores):
    texto = (texto or '').strip()
    if not texto:
        return None
    if texto.isascii() and texto.isdigit():
        return int(texto)
    errores.append(mensaje)
    return None


def leer_filtros(params):
    """``(Filtros, errores)`` a partir de los parámetros de la URL. Un valor inválido
    se ignora y se informa en ``errores`` (no rompe la pantalla); si hay errores el
    reporte no debe mostrar datos, para no confundir un reporte vacío con uno filtrado."""
    errores = []
    desde = _fecha(params.get('fecha_desde'), 'desde', errores)
    hasta = _fecha(params.get('fecha_hasta'), 'hasta', errores)
    if desde and hasta and desde > hasta:
        errores.append('La fecha "desde" no puede ser posterior a la fecha "hasta".')

    moneda_id = _entero(params.get('moneda'), 'La moneda elegida no es válida.', errores)
    cliente_id = _entero(params.get('cliente'), 'El cliente elegido no es válido.', errores)

    filtros = Filtros(
        desde=desde,
        hasta=hasta,
        tipo=_opcion(params.get('tipo'), Transaccion.TIPOS, 'tipo', errores),
        moneda_id=moneda_id,
        estado=_opcion(params.get('estado'), Transaccion.ESTADOS, 'estado', errores),
        modalidad=_opcion(params.get('modalidad'), MODALIDADES, 'modalidad', errores),
        cliente_id=cliente_id,
    )
    return filtros, errores


def transacciones_filtradas(filtros, solo_exitosas=False):
    """Transacciones que cumplen los filtros, de la más nueva a la más vieja.
    ``solo_exitosas`` fuerza ``EXITOSA`` (la base de las ganancias)."""
    consulta = Transaccion.objects.select_related(
        'cliente', 'moneda', 'moneda_destino', 'metodo_pago', 'medio_pago'
    ).order_by('-fecha_hora', '-id')
    if filtros.desde:
        consulta = consulta.filter(fecha_hora__date__gte=filtros.desde)
    if filtros.hasta:
        consulta = consulta.filter(fecha_hora__date__lte=filtros.hasta)
    if filtros.tipo:
        consulta = consulta.filter(tipo=filtros.tipo)
    if filtros.moneda_id:
        consulta = consulta.filter(
            Q(moneda_id=filtros.moneda_id) | Q(moneda_destino_id=filtros.moneda_id)
        )
    if filtros.modalidad:
        consulta = consulta.filter(modalidad=filtros.modalidad)
    if filtros.cliente_id:
        consulta = consulta.filter(cliente_id=filtros.cliente_id)
    if solo_exitosas:
        consulta = consulta.filter(estado=ESTADO_QUE_GANA)
    elif filtros.estado:
        consulta = consulta.filter(estado=filtros.estado)
    return consulta


def _agregados(consulta):
    """Totales de una consulta de transacciones: operaciones, monto y comisión
    (los dos últimos solo de las ``EXITOSA``, que son las que cuentan)."""
    exitosas = Q(estado=ESTADO_QUE_GANA)
    return consulta.aggregate(
        operaciones=Count('id'),
        exitosas=Count('id', filter=exitosas),
        monto=Sum('monto_total', filter=exitosas),
        comision=Sum('monto_comision', filter=exitosas),
    )


def _fila(datos, **extra):
    return {
        **extra,
        'operaciones': datos['operaciones'] or 0,
        'exitosas': datos['exitosas'] or 0,
        'monto': datos['monto'] or CERO,
        'comision': datos['comision'] or CERO,
    }


def _agrupar(consulta, campo):
    """Totales por cada valor de ``campo`` (``values()`` + agregados), ordenados por ese valor."""
    exitosas = Q(estado=ESTADO_QUE_GANA)
    return list(
        consulta.order_by().values(campo).annotate(
            operaciones=Count('id'),
            exitosas=Count('id', filter=exitosas),
            monto=Sum('monto_total', filter=exitosas),
            comision=Sum('monto_comision', filter=exitosas),
        ).order_by(campo)
    )


def resumen_transacciones(consulta):
    """Totales del reporte de transacciones: general, por estado, por tipo y por moneda."""
    tipos = dict(Transaccion.TIPOS)
    estados = dict(Transaccion.ESTADOS)
    por_estado = [
        {'estado': f['estado'], 'etiqueta': estados.get(f['estado'], f['estado']),
         'operaciones': f['operaciones']}
        for f in consulta.order_by().values('estado').annotate(operaciones=Count('id')).order_by('estado')
    ]
    return {
        'total': _fila(_agregados(consulta)),
        'por_estado': por_estado,
        'por_tipo': [
            _fila(f, tipo=f['tipo'], etiqueta=tipos.get(f['tipo'], f['tipo']))
            for f in _agrupar(consulta, 'tipo')
        ],
        'por_moneda': [
            _fila(f, moneda=f['moneda__codigo'])
            for f in _agrupar(consulta, 'moneda__codigo')
        ],
    }


def ganancias(filtros, agrupar='dia'):
    """Reporte de ganancias por comisión de las operaciones ``EXITOSA`` que cumplen los
    filtros. ``agrupar`` es ``'dia'``, ``'semana'`` o ``'mes'``.

    Devuelve ``{'total', 'por_periodo', 'por_moneda', 'por_cliente', 'por_tipo', 'por_modalidad'}``; cada
    grupo trae ``operaciones``, ``monto`` (operado, en Gs) y ``comision`` (la ganancia, en
    Gs). La suma de la comisión de cualquiera de los desgloses es el total general.
    """
    if agrupar not in _TRUNC:
        agrupar = 'dia'
    consulta = transacciones_filtradas(filtros, solo_exitosas=True)
    tipos = dict(Transaccion.TIPOS)
    modalidades = dict(MODALIDADES)

    def simple(campo):
        return _agrupar(consulta, campo)

    periodos = (
        consulta.order_by().annotate(periodo=_TRUNC[agrupar]('fecha_hora'))
        .values('periodo').annotate(
            operaciones=Count('id'), monto=Sum('monto_total'), comision=Sum('monto_comision'),
        ).order_by('periodo')
    )
    total = _fila(_agregados(consulta))
    categorias = dict(Cliente.CATEGORIA_CHOICES)
    clientes = (
        consulta.order_by().values('cliente_id', 'cliente__nombre', 'cliente__categoria')
        .annotate(operaciones=Count('id'), monto=Sum('monto_total'), comision=Sum('monto_comision'))
        .order_by('-comision', 'cliente__nombre')
    )
    return {
        'agrupar': agrupar,
        'total': total,
        'por_cliente': [
            {
                'cliente_id': f['cliente_id'], 'cliente': f['cliente__nombre'],
                'categoria': categorias.get(f['cliente__categoria'], f['cliente__categoria']),
                'operaciones': f['operaciones'], 'monto': f['monto'] or CERO,
                'comision': f['comision'] or CERO,
                'porcentaje': porcentaje(f['comision'] or CERO, total['comision']),
            }
            for f in clientes
        ],
        'por_periodo': [
            {'periodo': f['periodo'], 'operaciones': f['operaciones'],
             'monto': f['monto'] or CERO, 'comision': f['comision'] or CERO}
            for f in periodos
        ],
        'por_moneda': [_fila(f, moneda=f['moneda__codigo']) for f in simple('moneda__codigo')],
        'por_tipo': [
            _fila(f, tipo=f['tipo'], etiqueta=tipos.get(f['tipo'], f['tipo'])) for f in simple('tipo')
        ],
        'por_modalidad': [
            _fila(f, modalidad=f['modalidad'], etiqueta=modalidades.get(f['modalidad'], f['modalidad']))
            for f in simple('modalidad')
        ],
    }


def porcentaje(parte, total):
    """Qué porcentaje es ``parte`` de ``total``, con un decimal (0 si el total es 0)."""
    if not total:
        return CERO
    return (Decimal(parte) * 100 / Decimal(total)).quantize(Decimal('0.1'))


def etiqueta_periodo(periodo, agrupar):
    """Texto de un período del desglose: ``15/11/2026``, ``semana del 09/11/2026`` o ``11/2026``."""
    if isinstance(periodo, datetime):
        periodo = periodo.date()
    if agrupar == 'mes':
        return f'{periodo:%m/%Y}'
    if agrupar == 'semana':
        return f'semana del {periodo:%d/%m/%Y}'
    return f'{periodo:%d/%m/%Y}'
