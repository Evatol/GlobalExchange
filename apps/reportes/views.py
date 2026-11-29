"""apps/reportes/views.py - pantallas de reportes (transacciones y ganancias).

Cada pantalla muestra el reporte filtrado y, con ``?formato=csv|excel|pdf``, lo descarga
con los mismos filtros: el archivo siempre coincide con lo que se ve.

* Reporte de transacciones y reporte de ganancias: administrador y analista. El analista
  consulta todo en solo lectura (clientes, facturas, banco, historial), así que también ve las
  ganancias; el cajero y el usuario final no acceden a ninguno.
"""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpResponseBadRequest
from django.shortcuts import render

from apps.divisas.models import Moneda
from apps.transacciones.models import Transaccion
from apps.usuarios.models import Cliente
from apps.usuarios.permissions import ADMINISTRADOR, ANALISTA, tiene_rol

from . import services
from .exportadores import FORMATOS, Reporte, Seccion, exportar, formatear

POR_PAGINA = 50


def _exigir_rol(request, roles, mensaje):
    if not tiene_rol(request.user, roles):
        raise PermissionDenied(mensaje)


def _tipo_de_moneda(t):
    return f'{t.moneda.codigo} → {t.moneda_destino.codigo}' if t.moneda_destino_id else t.moneda.codigo


def _contexto_filtros(filtros, request):
    return {
        'monedas': Moneda.objects.filter(estado=True).order_by('codigo'),
        'tipos': Transaccion.TIPOS,
        'estados': Transaccion.ESTADOS,
        'modalidades': services.MODALIDADES,
        'clientes': Cliente.objects.order_by('nombre'),
        'filtros': {
            'fecha_desde': request.GET.get('fecha_desde', ''),
            'fecha_hasta': request.GET.get('fecha_hasta', ''),
            'tipo': filtros.tipo,
            'moneda': str(filtros.moneda_id or ''),
            'cliente': str(filtros.cliente_id or ''),
            'estado': filtros.estado,
            'modalidad': filtros.modalidad,
        },
    }


def _consulta_sin_pagina(request):
    """Los parámetros de la URL sin ``page`` ni ``formato``, para los enlaces de descarga y de paginación."""
    parametros = request.GET.copy()
    parametros.pop('page', None)
    parametros.pop('formato', None)
    return parametros.urlencode()


def _descargar(request, errores, armar_reporte):
    """Respuesta de descarga, o ``None`` si no se pidió un formato."""
    formato = request.GET.get('formato')
    if not formato:
        return None
    if formato.lower() not in FORMATOS:
        return HttpResponseBadRequest('Formato no válido: usá csv, excel o pdf.')
    if errores:
        return HttpResponseBadRequest(' '.join(errores))
    return exportar(armar_reporte(), formato)


# ---------------------------------------------------------------------------
# Reporte de transacciones
# ---------------------------------------------------------------------------

def _reporte_transacciones(filtros, consulta, resumen):
    por_tipo = Seccion(
        'Resumen por tipo',
        ['Tipo', 'Operaciones', 'Exitosas', 'Monto operado (Gs)', 'Comisión (Gs)'],
        [[f['etiqueta'], f['operaciones'], f['exitosas'], f['monto'], f['comision']]
         for f in resumen['por_tipo']],
        total=['Total', resumen['total']['operaciones'], resumen['total']['exitosas'],
               resumen['total']['monto'], resumen['total']['comision']],
        numericas=(1, 2, 3, 4),
    )
    por_moneda = Seccion(
        'Resumen por moneda',
        ['Moneda', 'Operaciones', 'Exitosas', 'Monto operado (Gs)', 'Comisión (Gs)'],
        [[f['moneda'], f['operaciones'], f['exitosas'], f['monto'], f['comision']]
         for f in resumen['por_moneda']],
        total=['Total', resumen['total']['operaciones'], resumen['total']['exitosas'],
               resumen['total']['monto'], resumen['total']['comision']],
        numericas=(1, 2, 3, 4),
    )
    por_estado = Seccion(
        'Resumen por estado',
        ['Estado', 'Operaciones'],
        [[f['etiqueta'], f['operaciones']] for f in resumen['por_estado']],
        total=['Total', resumen['total']['operaciones']],
        numericas=(1,),
    )
    detalle = Seccion(
        'Detalle',
        ['ID', 'Fecha', 'Cliente', 'Tipo', 'Moneda', 'Cantidad', 'Tasa', 'Comisión (Gs)',
         'Monto total (Gs)', 'Modalidad', 'Estado'],
        [[t.id, t.fecha_hora, t.cliente.nombre, t.get_tipo_display(), _tipo_de_moneda(t),
          t.cantidad, t.tasa_cambio, t.monto_comision, t.monto_total, t.modalidad.title(),
          t.get_estado_display()]
         for t in consulta],
        total=['', '', '', '', '', '', 'Total (exitosas)', resumen['total']['comision'],
               resumen['total']['monto'], '', ''],
        numericas=(0, 5, 6, 7, 8),
    )
    return Reporte(
        titulo='Reporte de transacciones', filtros=filtros.descripcion(),
        secciones=[por_tipo, por_moneda, por_estado, detalle], archivo='reporte_transacciones',
    )


@login_required
def reporte_transacciones_view(request):
    """Reporte de transacciones con filtros (fechas, tipo, moneda, estado y modalidad),
    totales por tipo, moneda y estado, y descarga en CSV, Excel o PDF."""
    _exigir_rol(
        request, (ADMINISTRADOR, ANALISTA),
        'El reporte de transacciones es solo para administradores y analistas.',
    )
    filtros, errores = services.leer_filtros(request.GET)
    consulta = (
        services.transacciones_filtradas(filtros) if not errores else Transaccion.objects.none()
    )
    resumen = services.resumen_transacciones(consulta)

    descarga = _descargar(
        request, errores, lambda: _reporte_transacciones(filtros, consulta, resumen)
    )
    if descarga is not None:
        return descarga

    pagina = Paginator(consulta, POR_PAGINA).get_page(request.GET.get('page'))
    return render(request, 'reportes/reporte_transacciones.html', {
        'usuario': request.user,
        'errores': errores,
        'resumen': resumen,
        'pagina': pagina,
        'query_filtros': _consulta_sin_pagina(request),
        'filtros_texto': filtros.descripcion(),
        **_contexto_filtros(filtros, request),
    })


# ---------------------------------------------------------------------------
# Reporte de ganancias
# ---------------------------------------------------------------------------

def _reporte_ganancias(filtros, datos):
    total = datos['total']
    fila_total = ['Total', total['operaciones'], total['monto'], total['comision']]
    columnas = ['Operaciones', 'Monto operado (Gs)', 'Ganancia por comisión (Gs)']

    def seccion(titulo, primera, filas):
        return Seccion(
            titulo, [primera] + columnas, filas, total=list(fila_total), numericas=(1, 2, 3)
        )

    agrupar = datos['agrupar']
    return Reporte(
        titulo='Reporte de ganancias por comisión', filtros=filtros.descripcion(),
        archivo='reporte_ganancias',
        secciones=[
            seccion(
                'Ganancias por período', dict(services.AGRUPACIONES)[agrupar].replace('Por ', '').capitalize(),
                [[services.etiqueta_periodo(f['periodo'], agrupar), f['operaciones'], f['monto'], f['comision']]
                 for f in datos['por_periodo']],
            ),
            seccion(
                'Ganancias por moneda', 'Moneda',
                [[f['moneda'], f['operaciones'], f['monto'], f['comision']] for f in datos['por_moneda']],
            ),
            Seccion(
                'Ganancias por cliente',
                ['Cliente', 'Operaciones', 'Monto operado (Gs)', 'Ganancia por comisión (Gs)',
                 '% de la ganancia'],
                [[f'{f["cliente"]} · {f["categoria"]}', f['operaciones'], f['monto'], f['comision'],
                  f'{formatear(f["porcentaje"], 1)} %']
                 for f in datos['por_cliente']],
                total=['Total', total['operaciones'], total['monto'], total['comision'],
                       '100,0 %' if total['comision'] else '0,0 %'],
                numericas=(1, 2, 3, 4),
            ),
            seccion(
                'Ganancias por tipo de operación', 'Tipo',
                [[f['etiqueta'], f['operaciones'], f['monto'], f['comision']] for f in datos['por_tipo']],
            ),
            seccion(
                'Ganancias por modalidad', 'Modalidad',
                [[f['etiqueta'], f['operaciones'], f['monto'], f['comision']] for f in datos['por_modalidad']],
            ),
        ],
    )


@login_required
def reporte_ganancias_view(request):
    """Reporte de ganancias por comisión (solo operaciones exitosas), por período, moneda,
    tipo y modalidad, con total general y descarga en CSV, Excel o PDF."""
    _exigir_rol(
        request, (ADMINISTRADOR, ANALISTA),
        'El reporte de ganancias es solo para administradores y analistas.',
    )
    filtros, errores = services.leer_filtros(request.GET)
    agrupar = request.GET.get('agrupar', 'dia')
    if agrupar not in dict(services.AGRUPACIONES):
        errores.append('La agrupación elegida no es válida.')
        agrupar = 'dia'
    # Las ganancias son siempre de las exitosas: el filtro por estado no aplica.
    filtros.estado = ''
    if errores:
        datos = {
            'agrupar': agrupar, 'por_periodo': [], 'por_moneda': [], 'por_tipo': [],
            'por_modalidad': [], 'por_cliente': [],
            'total': {'operaciones': 0, 'exitosas': 0, 'monto': 0, 'comision': 0},
        }
    else:
        datos = services.ganancias(filtros, agrupar)

    descarga = _descargar(request, errores, lambda: _reporte_ganancias(filtros, datos))
    if descarga is not None:
        return descarga

    periodos = [
        {**f, 'etiqueta': services.etiqueta_periodo(f['periodo'], agrupar)}
        for f in datos['por_periodo']
    ]
    return render(request, 'reportes/reporte_ganancias.html', {
        'usuario': request.user,
        'errores': errores,
        'datos': datos,
        'periodos': periodos,
        'agrupar': agrupar,
        'agrupaciones': services.AGRUPACIONES,
        'query_filtros': _consulta_sin_pagina(request),
        'filtros_texto': filtros.descripcion(),
        **_contexto_filtros(filtros, request),
    })
