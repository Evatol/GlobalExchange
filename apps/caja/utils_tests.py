"""Ayudas para las pruebas del envío de fondos (no es un módulo de pruebas)."""
from . import fondos


def recibir_lo_enviado(envio, cajero):
    """El cajero cuenta exactamente lo que el administrador envió."""
    contados = {d.billete_id: d.cantidad_enviada for d in envio.detalles.all()}
    return fondos.recibir_envio(envio, cajero, contados)


def abrir_demo(caja):
    """Abre la caja de la demo recibiendo el envío de fondos que deja el seed."""
    return recibir_lo_enviado(caja.envios_fondos.get(), caja.cajero)
