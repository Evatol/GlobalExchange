# Reportes de transacciones y de ganancias

Pantallas del menú **Reportes** (código en `apps/reportes/`). Los dos reportes se pueden
descargar en **PDF, Excel y CSV** con los mismos filtros que se ven en pantalla.

| Reporte | URL | Quién lo ve |
|---|---|---|
| Transacciones | `/api/reportes/transacciones/` | Administrador y analista |
| Ganancias | `/api/reportes/ganancias/` | Administrador y analista |

El analista consulta todo en solo lectura (clientes, facturas, banco, historial), por eso también ve
las ganancias. El cajero y el usuario final no tienen acceso a ninguno (acceso denegado).

## Reporte de transacciones
- **Filtros** (se pueden combinar): fecha desde/hasta, tipo (compra, venta, cambio), moneda,
  cliente, estado y modalidad (digital, presencial o terminal de autoservicio).
- **Qué muestra:** cuatro tarjetas (operaciones, monto operado, comisión cobrada y operaciones
  por estado), resúmenes por tipo y por moneda, y el detalle paginado de a 50 con fecha,
  cliente, tipo, moneda, cantidad, tasa, comisión, total, modalidad y estado.
- **Totales:** cuentan todas las operaciones, pero el *monto operado* y la *comisión* suman
  **solo las exitosas**, para no mezclar plata que nunca se movió.
- **Descarga:** el archivo trae el resumen por tipo, por moneda y por estado, y el detalle
  completo (no solo la página visible) con una fila de totales. En Excel cada sección es una
  hoja.

## Reporte de ganancias
- **Definición:** la ganancia de la casa es la **comisión** cobrada en cada operación
  (`monto_comision`, en guaraníes). Solo cuentan las operaciones **exitosas**: las canceladas,
  fallidas, pendientes y **anuladas** no suman (una anulación revierte la operación y su
  comisión). El *spread* entre cotización de compra y de venta no se incluye: no se guarda por
  operación.
- **Período:** rango de fechas libre y agrupación por **día, semana (desde el lunes) o mes**.
- **Desgloses:** por período, por moneda, **por cliente**, por tipo de operación y por modalidad.
  La suma de cualquiera de ellos es el total general.
- **Por cliente:** cada cliente con su categoría, operaciones, monto operado, ganancia y qué
  porcentaje del total representa, de mayor a menor ganancia. La comisión que paga cada uno
  depende de su preferencia de tipo de cambio (mayorista 0,5 %, preferencial 1 %, estándar 1,5 %).
  También se puede filtrar el reporte entero por un cliente.
- **Cambio entre divisas:** la comisión se imputa a la moneda que entrega el cliente.
- El filtro por estado no existe aquí: las ganancias son siempre de las exitosas.

## Detalles a tener en cuenta
- Los importes están en **guaraníes**. Las cantidades están en la moneda de cada operación y
  nunca se suman entre monedas.
- Las fechas son las del sistema (UTC), igual que el historial de transacciones.
- Con filtros inválidos (fecha mal escrita, desde posterior a hasta) la pantalla avisa y no
  muestra datos, y la descarga responde 400, para no confundir un error con un período vacío.
- El historial de transacciones de **Operaciones → Historial** sigue existiendo: es la consulta
  de cada cliente. Este módulo es el reporte de gestión de la casa de cambio.

## Datos de demostración
`seed_datos_demo` deja pocas operaciones. Para que los reportes tengan contenido:

```bash
python manage.py seed_reportes_demo            # ~90 operaciones en los últimos 75 días
python manage.py seed_reportes_demo --cantidad 150 --dias 120
```

Los scripts `levantar_sistema.sh` y `desplegar.sh` ya lo ejecutan. Es idempotente y determinista
(el mismo histórico en cada instalación). Crea las operaciones directamente: **no mueve saldos
del banco, stock de caja ni facturas**.

## Estructura
- `services.py`: filtros y cálculos (la única definición de qué cuenta como ganancia).
- `exportadores.py`: vuelca un `Reporte` a CSV, Excel o PDF.
- `views.py` y `templates/reportes/`: las dos pantallas.
- Las pruebas están en `test_reportes.py` y `test_seed_reportes.py`.
