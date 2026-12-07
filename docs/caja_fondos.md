# Envío de fondos a la caja del cajero

La caja **no tiene billetes por sí sola**. El efectivo llega por un circuito entre el
administrador y el cajero (código en `apps/caja/fondos.py`):

```
Administrador envía fondos ─► ENVIADO ─► el cajero cuenta y confirma ─► RECIBIDO
                                          (si su caja estaba cerrada, se abre y empieza el turno)

Cajero solicita fondos ─► PENDIENTE ─► el administrador envía ─► ATENDIDA
```

## Apertura del turno
1. El administrador entra a **Gestión → Cajas → Enviar fondos** y elige cuántos billetes manda
   de cada denominación. El envío queda **en camino**: todavía no cuenta como stock.
2. El cajero recibe un aviso y entra a **Fondos**. Cuenta los billetes **sin ver cuántos le
   mandaron** y confirma. Si su caja estaba cerrada, confirmar la primera recepción la **abre**.
3. El stock sube con lo que el cajero **contó**. Si no coincide con lo enviado, la recepción no
   se bloquea: la **diferencia queda registrada** (se ve en el historial de ambos) y se avisa al
   administrador con el detalle por denominación.

El cajero no puede abrir su caja sin haber recibido fondos, y el administrador ya no abre cajas.

## Pedir más fondos
- El cajero va a **Fondos → Solicitar más fondos**, elige la **moneda** y el **monto**. Un pedido
  pendiente por moneda a la vez; puede cancelarlo.
- El administrador ve el pedido en **Gestión → Fondos de caja**, pulsa **Atender** y elige con qué
  billetes de esa moneda lo cubre (no tiene que ser exactamente el monto pedido).
- Al confirmar el cajero la recepción, el efectivo suma al stock de la caja abierta.

## Aviso por umbral
Cuando el stock de una moneda baja del **mínimo** configurado en *Límites de Stock*, el sistema
avisa (notificación y alerta en Mi Caja y en el mostrador) al **cajero que opera la caja**, con un
enlace para **solicitar fondos**. El pedido lo hace el cajero; no se crea solo.

## Estados
| Objeto | Estados |
|---|---|
| Envío de fondos | `ENVIADO` → `RECIBIDO` (o `CANCELADO` por el administrador antes de recibirse) |
| Pedido de fondos | `PENDIENTE` → `ATENDIDA` (o `CANCELADA` por el cajero) |

Cancelar un envío que atendía un pedido devuelve el pedido a `PENDIENTE`.

## Datos de demostración
`seed_datos_demo` deja la caja de `cajero_demo` **cerrada y vacía**, con un envío de 10 billetes de
cada denominación esperando que el cajero lo cuente (el envío figura enviado por `admin_demo`).
Las **terminales de autoservicio** no usan este circuito: tienen su propio stock y no tienen cajero.
