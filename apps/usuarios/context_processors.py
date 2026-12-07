"""Datos que necesita la barra de navegación de todas las pantallas (rediseño oscuro).

Así cada vista no tiene que pasar ``es_administrador`` ni ``puede_gestionar_divisas``
para que se dibuje la barra: se calculan acá, y solo si el template los usa
(``SimpleLazyObject``), para no gastar una consulta en las pantallas que no los miran.

Una vista que ya pase esas mismas claves en su contexto (como ``menu_principal_view``)
las pisa: el contexto de la vista tiene prioridad sobre el de los context processors.
"""

from django.utils.functional import SimpleLazyObject

from .permissions import ADMINISTRADOR, ANALISTA, tiene_rol

# Cada enlace de la barra -> sección del desplegable que lo contiene y los nombres de URL
# que lo dejan marcado como "página actual" (la pantalla del enlace y sus pantallas de detalle
# o edición).
_ENLACES = {
    # Operaciones
    'operar_divisa': ('operaciones', ('operar_divisa', 'operacion_detalle')),
    'historial_transacciones': ('operaciones', ('historial_transacciones',)),
    'lista_facturas': ('operaciones', ('lista_facturas', 'detalle_factura')),
    'gestion_medios_pago': ('operaciones', ('gestion_medios_pago', 'medio_pago_editar')),
    # Divisas
    'pantalla-publica': ('divisas', ('pantalla-publica',)),
    'gestion_cotizaciones': ('divisas', ('gestion_cotizaciones', 'cotizacion_editar')),
    'gestion_monedas': ('divisas', ('gestion_monedas', 'moneda_editar')),
    # Reportes
    'reporte_transacciones': ('reportes', ('reporte_transacciones',)),
    'reporte_ganancias': ('reportes', ('reporte_ganancias',)),
    # Gestión
    'gestion_clientes': ('gestion', ('gestion_clientes', 'cliente_editar')),
    'gestion_cuentas_banco': ('gestion', ('gestion_cuentas_banco', 'cuenta_banco_detalle')),
    'gestion_sucursales': ('gestion', ('gestion_sucursales', 'sucursal_editar')),
    'gestion_cajas': ('gestion', ('gestion_cajas', 'caja_balance', 'caja_cerrar_admin')),
    'gestion_fondos': ('gestion', ('gestion_fondos', 'caja_enviar_fondos')),
    'gestion_terminales': ('gestion', ('gestion_terminales', 'terminal_editar')),
    'gestion_denominaciones': ('gestion', ('gestion_denominaciones',)),
    'gestion_limites_stock': ('gestion', ('gestion_limites_stock',)),
    'gestion_metodos_pago': ('gestion', ('gestion_metodos_pago', 'metodo_pago_editar')),
    'gestion_roles': ('gestion', ('gestion_roles',)),
    # Barra del cajero (no tiene desplegables: la sección es el propio enlace)
    'mi_caja': ('cajero', ('mi_caja', 'caja_cerrar')),
    'mis_fondos': ('cajero', ('mis_fondos',)),
    'mostrador': ('cajero', ('mostrador',)),
}

_POR_URL = {url: (seccion, item) for item, (seccion, urls) in _ENLACES.items() for url in urls}


def navegacion(request):
    """Variables de la barra: roles (para mostrar u ocultar enlaces) y enlace/sección activos."""
    resolver = getattr(request, 'resolver_match', None)
    url_name = resolver.url_name if resolver else ''
    seccion, item = _POR_URL.get(url_name, ('', ''))
    user = getattr(request, 'user', None)
    autenticado = bool(user is not None and user.is_authenticated)
    return {
        'nav_url': url_name,
        'nav_seccion': seccion,
        'nav_item': item,
        # El rol 'administrador' de Keycloak se refleja como is_staff (ver views._es_administrador).
        'es_administrador': SimpleLazyObject(lambda: autenticado and user.is_staff),
        'puede_gestionar_divisas': SimpleLazyObject(
            lambda: autenticado and tiene_rol(user, (ADMINISTRADOR, ANALISTA))
        ),
    }
