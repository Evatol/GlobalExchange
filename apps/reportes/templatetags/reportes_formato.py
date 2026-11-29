from django import template

from apps.reportes.exportadores import formatear

register = template.Library()


@register.filter
def numero(valor):
    """Número con el mismo formato que los archivos exportados: ``1.234.567`` y ``12,50``."""
    return formatear(valor)


@register.filter
def pct(valor):
    """Porcentaje con un decimal, igual que en los archivos exportados: ``12,5 %``."""
    return f'{formatear(valor, 1)} %'
