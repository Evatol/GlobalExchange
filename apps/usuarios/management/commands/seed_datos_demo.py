"""Carga los datos de negocio necesarios para probar el sistema de punta a
punta: monedas con su cotización, métodos de pago, clientes de cada
categoría (para ver la comisión diferenciada y el límite por operación), la
asociación de ``cliente_demo`` a uno de ellos, y sus cuentas en el banco
simulado con un medio de pago por cada tipo (efectivo, cuenta, billetera y
tarjeta de crédito).

Para el módulo de caja: la moneda local (guaraní), las denominaciones de
billetes, una sucursal con ``cajero_demo`` asignado y su caja **cerrada y vacía**,
con un envío de fondos del administrador esperando que el cajero lo cuente para
abrirla (solo la primera vez: si ya hubo envíos o se abrió, no se toca).

También deja listas las terminales de autoservicio (cada una es una sucursal
con su propio cajero técnico, su caja abierta y su stock inicial de billetes)
y algunas operaciones exitosas de ``cliente_demo`` con su factura emitida,
para poder consultar y descargar facturas.

Complementa a ``seed_usuarios_demo``, que crea los usuarios en Keycloak:
ese deja las credenciales listas, este deja con qué operar.

Es **idempotente**: correrlo de nuevo no duplica nada.

Uso::

    python manage.py seed_datos_demo
    python manage.py seed_datos_demo --usuario otro_usuario
"""

from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from django.contrib.auth.models import Group, User

from apps.banco import services as banco
from apps.banco.models import CuentaBancaria
from apps.caja import fondos, services as caja_services
from apps.caja.models import AsignacionCajero, Billete, Caja, LimiteStock, Sucursal, Terminal
from apps.divisas.models import Moneda, TasaCambio
from apps.facturacion.models import Factura
from apps.transacciones.models import MedioPagoCliente, MetodoPago, Transaccion
from apps.usuarios.models import Cliente, Usuario

MONEDAS = [
    # (codigo, nombre, simbolo, tasa_compra, tasa_venta)
    ('USD', 'Dólar estadounidense', '$', Decimal('7300'), Decimal('7400')),
    ('EUR', 'Euro', '€', Decimal('7900'), Decimal('8050')),
    ('BRL', 'Real brasileño', 'R$', Decimal('1350'), Decimal('1420')),
]

# Moneda local: los importes de las operaciones están en guaraníes. Está en el
# catálogo porque la caja la necesita (``settings.MONEDA_LOCAL_CODIGO``), pero
# no tiene cotización: no se compra ni se vende.
MONEDA_LOCAL = ('PYG', 'Guaraní', '₲')

# Denominaciones de billetes por moneda, y cuántos de cada una tiene la caja demo.
DENOMINACIONES = {
    'PYG': [2000, 5000, 10000, 20000, 50000, 100000],
    'USD': [1, 5, 10, 20, 50, 100],
    'EUR': [5, 10, 20, 50, 100, 200, 500],
    'BRL': [2, 5, 10, 20, 50, 100, 200],
}
BILLETES_POR_DENOMINACION = 10
# Límites de stock de billetes (RF107): (minimo, maximo) en la propia moneda. Con 10 billetes
# de cada denominación la caja demo arranca dentro de los límites, y el mínimo de USD está
# justo debajo del stock inicial (1.860) para que una compra de dólares dispare la alerta.
LIMITES_STOCK = {
    'USD': (Decimal('1850'), Decimal('3000')),
    'EUR': (Decimal('500'), Decimal('20000')),
    'PYG': (Decimal('500000'), Decimal('5000000')),
}
CAJERO_DEMO = 'cajero_demo'
SUCURSAL_DEMO = ('Casa Central', 'Asunción')

# Terminales de autoservicio (E4-195): cada una es una sucursal con su propio
# cajero técnico, su caja abierta y su stock de billetes.
# (nombre de la sucursal, dirección, usuario del cajero técnico)
TERMINALES = [
    ('Terminal Autoservicio Centro', 'Asunción, Shopping Centro', 'terminal_centro'),
]

# Operaciones exitosas de ejemplo de cliente_demo, cada una con su factura.
# (tipo, código de moneda, cantidad). Se reconocen por la marca de abajo, que
# es lo que permite no duplicarlas al volver a correr el comando.
OPERACIONES_DEMO = [
    ('COMPRA', 'USD', Decimal('100')),
    ('VENTA', 'EUR', Decimal('50')),
    ('COMPRA', 'BRL', Decimal('200')),
]
MARCA_OPERACION_DEMO = 'Operación de demostración (seed_datos_demo)'

METODOS_PAGO = [
    ('Efectivo', MetodoPago.TIPO_EFECTIVO),
    ('Transferencia bancaria', MetodoPago.TIPO_TRANSFERENCIA),
    ('Billetera electrónica', MetodoPago.TIPO_BILLETERA),
    ('Tarjeta de crédito', MetodoPago.TIPO_TARJETA_CREDITO),
]

CLIENTES = [
    # (nombre, documento, categoria, preferencia de tipo de cambio)
    ('Comercial Uno', '80012345-6', Cliente.CATEGORIA_MAYORISTA, Cliente.PREFERENCIA_MAYORISTA),
    ('Comercial Dos', '80099999-1', Cliente.CATEGORIA_MINORISTA, Cliente.PREFERENCIA_ESTANDAR),
    ('Importadora Tres', '80077777-3', Cliente.CATEGORIA_VIP, Cliente.PREFERENCIA_PREFERENCIAL),
]

# Cuentas del banco del primer cliente y el medio de pago con el que las usa:
# (alias, método, número, entidad, tipo de cuenta, saldo, línea de crédito).
# La tarjeta tiene menos línea que el límite de un mayorista (1.000.000 Gs),
# para poder mostrar un pago rechazado por saldo insuficiente.
MEDIOS_DEL_CLIENTE = [
    ('Caja chica', 'Efectivo', 'EF-001', None, None, None, None),
    (
        'Cuenta Itaú', 'Transferencia bancaria', 'CA-1001', 'Banco Itaú',
        CuentaBancaria.TIPO_CUENTA, Decimal('5000000.00'), Decimal('0.00'),
    ),
    (
        'Tigo Money', 'Billetera electrónica', '0981-123456', 'Tigo Money',
        CuentaBancaria.TIPO_BILLETERA, Decimal('150000.00'), Decimal('0.00'),
    ),
    (
        'Visa Itaú', 'Tarjeta de crédito', '4111-0000-0000-1111', 'Banco Itaú',
        CuentaBancaria.TIPO_TARJETA_CREDITO, Decimal('0.00'), Decimal('500000.00'),
    ),
]


class Command(BaseCommand):
    help = (
        'Carga datos de demostración (monedas, cotizaciones, métodos de pago, '
        'clientes, terminales, cajas con stock y facturas de ejemplo) para '
        'poder probar el sistema. Idempotente.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--usuario',
            default='cliente_demo',
            help='Usuario a asociar al primer cliente (default: cliente_demo).',
        )

    @transaction.atomic
    def handle(self, *args, **options):
        self.stdout.write(self.style.MIGRATE_HEADING('Monedas y cotizaciones:'))
        for codigo, nombre, simbolo, compra, venta in MONEDAS:
            moneda, creada = Moneda.objects.get_or_create(
                codigo=codigo,
                defaults={'nombre': nombre, 'simbolo': simbolo, 'estado': True},
            )
            tasa = TasaCambio.objects.filter(moneda=moneda, estado=True).first()
            if tasa is None:
                TasaCambio.objects.create(
                    moneda=moneda, tasa_compra=compra, tasa_venta=venta,
                    origen='Banco Central', estado=True,
                )
                detalle = f'compra {compra} / venta {venta}'
            else:
                detalle = f'ya tenía cotización ({tasa.tasa_compra} / {tasa.tasa_venta})'
            marca = 'creada' if creada else 'ya existía'
            self.stdout.write(f'  {codigo}: {marca}, {detalle}')

        self.stdout.write(self.style.MIGRATE_HEADING('Métodos de pago:'))
        metodos = {}
        for nombre, tipo in METODOS_PAGO:
            # update_or_create: corrige el tipo de los que se crearon cuando
            # el tipo era texto libre.
            metodo, creado = MetodoPago.objects.update_or_create(
                nombre=nombre, defaults={'tipo': tipo},
            )
            metodos[nombre] = metodo
            self.stdout.write(f'  {nombre}: {"creado" if creado else "ya existía"}')

        self.stdout.write(self.style.MIGRATE_HEADING('Clientes:'))
        clientes = []
        for nombre, doc, categoria, preferencia in CLIENTES:
            cliente, creado = Cliente.objects.get_or_create(
                documento=doc,
                defaults={
                    'nombre': nombre, 'tipo': 'JURIDICA', 'razon_social': f'{nombre} S.A.',
                    'categoria': categoria, 'preferencia_tipo_cambio': preferencia,
                },
            )
            clientes.append(cliente)
            self.stdout.write(
                f'  {cliente.nombre}: {"creado" if creado else "ya existía"} '
                f'({cliente.get_categoria_display()}, {_limite(cliente)})'
            )

        # El Usuario de negocio normalmente lo crea el backend OIDC en el primer
        # login. Lo creamos acá para poder dejar la asociación lista sin obligar
        # a entrar primero: si después inicia sesión, el backend reutiliza este
        # mismo registro (busca por username).
        username = options['usuario']
        usuario, creado = Usuario.objects.get_or_create(
            username=username,
            defaults={
                'email': f'{username}@example.com',
                'nombres': username.split('_')[0].capitalize(),
                'apellidos': 'Demo',
            },
        )
        principal = clientes[0]
        usuario.clientes.add(principal)
        self.stdout.write(self.style.MIGRATE_HEADING('Asociación usuario/cliente:'))
        self.stdout.write(
            f'  {username} ({"creado" if creado else "ya existía"}) -> {principal.nombre}'
        )

        self.stdout.write(self.style.MIGRATE_HEADING('Banco y medios de pago del cliente:'))
        for alias, metodo, numero, entidad, tipo_cuenta, saldo, linea in MEDIOS_DEL_CLIENTE:
            if tipo_cuenta is not None and banco.buscar_cuenta(numero) is None:
                banco.abrir_cuenta(
                    numero=numero, tipo=tipo_cuenta, entidad=entidad,
                    titular_documento=principal.documento, titular_nombre=principal.nombre,
                    saldo=saldo, linea_credito=linea,
                )
            medio, creado = MedioPagoCliente.objects.get_or_create(
                cliente=principal, metodo_pago=metodos[metodo], identificador=numero,
                defaults={'alias': alias, 'titular': principal.nombre, 'estado': True},
            )
            disponible = medio.disponible
            detalle = 'sin saldo' if disponible is None else f'disponible {banco.formatear_guaranies(disponible)}'
            self.stdout.write(f'  {medio.alias}: {"creado" if creado else "ya existía"} ({detalle})')

        self._cargar_caja_demo()
        self._cargar_terminales()
        self._cargar_facturas_demo(usuario, principal, metodos['Efectivo'])

        self.stdout.write(self.style.SUCCESS(
            f'\nListo. {username} puede operar sobre "{principal.nombre}" '
            f'(comisión de {principal.get_preferencia_tipo_cambio_display()}, '
            f'{_limite(principal)}).'
        ))

    def _cargar_caja_demo(self):
        """Moneda local, denominaciones, sucursal, cajero y caja abierta."""
        self.stdout.write(self.style.MIGRATE_HEADING('Caja (sucursal, cajero y billetes):'))
        codigo, nombre, simbolo = MONEDA_LOCAL
        Moneda.objects.get_or_create(
            codigo=codigo, defaults={'nombre': nombre, 'simbolo': simbolo, 'estado': True},
        )
        for moneda_codigo, valores in DENOMINACIONES.items():
            moneda = Moneda.objects.filter(codigo=moneda_codigo).first()
            if moneda is None:
                continue
            for valor in valores:
                Billete.objects.get_or_create(moneda=moneda, denominacion=Decimal(valor))
        self.stdout.write(f'  Denominaciones: {Billete.objects.count()}')

        sucursal, _ = Sucursal.objects.get_or_create(
            nombre=SUCURSAL_DEMO[0], defaults={'direccion': SUCURSAL_DEMO[1]},
        )
        caja, detalle = self._cajero_y_caja(sucursal, CAJERO_DEMO)
        self.stdout.write(f'  Caja #{caja.pk} de {CAJERO_DEMO} en {sucursal.nombre}: {detalle}')

        # get_or_create: si el administrador ya cambio los limites, no se pisan.
        for moneda_codigo, (minimo, maximo) in LIMITES_STOCK.items():
            moneda = Moneda.objects.filter(codigo=moneda_codigo).first()
            if moneda is not None:
                LimiteStock.objects.get_or_create(
                    moneda=moneda, defaults={'minimo': minimo, 'maximo': maximo},
                )
        self.stdout.write(f'  Límites de stock: {LimiteStock.objects.count()} monedas')

    def _cajero_y_caja(self, sucursal, username):
        """Deja asignado a ``sucursal`` a un cajero y su caja.

        Crea el login con el grupo del rol cajero (como lo deja la
        sincronización con Keycloak: sin él no se puede asignar a la sucursal,
        RF105), el ``Usuario`` de negocio, la asignación y la caja. La caja se
        deja cerrada, con un envío de fondos del administrador, solo la primera vez: si ya se
        abrió (o cerró), no se toca, y por eso correr el comando de nuevo no
        duplica el stock. Devuelve ``(caja, detalle)``.
        """
        login, _ = User.objects.get_or_create(
            username=username, defaults={'email': f'{username}@example.com'},
        )
        login.groups.add(Group.objects.get_or_create(name='cajero')[0])
        cajero, _ = Usuario.objects.get_or_create(
            username=username,
            defaults={
                'email': f'{username}@example.com', 'nombres': 'Cajero', 'apellidos': 'Demo',
            },
        )
        AsignacionCajero.objects.get_or_create(sucursal=sucursal, usuario=cajero)
        caja, _ = Caja.objects.get_or_create(
            sucursal=sucursal, cajero=cajero,
            defaults={'saldo_inicial': Decimal('0'), 'saldo_actual': Decimal('0')},
        )
        if caja.fecha_apertura is None and not caja.envios_fondos.exists():
            # La caja empieza vacía y cerrada: el administrador envía el efectivo y el
            # cajero lo cuenta para abrirla (apps.caja.fondos).
            admin, _ = Usuario.objects.get_or_create(
                username='admin_demo',
                defaults={
                    'email': 'admin_demo@example.com', 'nombres': 'Admin', 'apellidos': 'Demo',
                },
            )
            carga = {
                b.id: BILLETES_POR_DENOMINACION for b in Billete.objects.filter(estado=True)
            }
            fondos.enviar_fondos(caja, admin, carga, nota='Fondos iniciales de la demo')
            detalle = (
                f'cerrada, con un envío de {BILLETES_POR_DENOMINACION} billetes de cada '
                f'denominación esperando que el cajero lo cuente'
            )
        else:
            detalle = f'ya estaba {caja.estado.lower()}'
        return caja, detalle

    def _cargar_terminales(self):
        """Terminales de autoservicio (``Terminal``): cada una con su sucursal, su caja
        abierta y su stock de billetes.

        Idempotente: una terminal se identifica por su nombre y no se vuelve a cargar su
        stock. Si la base ya tenía la terminal como una caja suelta de una sucursal (la
        carga de demostración anterior al modelo ``Terminal``), se adopta esa misma caja
        con su stock, sin duplicarla.
        """
        self.stdout.write(self.style.MIGRATE_HEADING('Terminales de autoservicio:'))
        for nombre, direccion, username in TERMINALES:
            sucursal, _ = Sucursal.objects.get_or_create(
                nombre=nombre, defaults={'direccion': direccion},
            )
            terminal = Terminal.objects.filter(nombre=nombre).first()
            if terminal is not None:
                detalle = f'ya existía (caja #{terminal.caja_id} {terminal.caja.estado.lower()})'
            else:
                heredada = Caja.objects.filter(
                    sucursal=sucursal, cajero__username=username, terminal__isnull=True,
                    estado='ABIERTA',
                ).first()
                if heredada is not None:
                    terminal = Terminal.objects.create(
                        nombre=nombre, sucursal=sucursal, estado=Terminal.ACTIVA, caja=heredada,
                    )
                    detalle = f'adoptó la caja #{heredada.pk} que ya tenía su stock'
                else:
                    terminal = caja_services.crear_terminal(
                        nombre, sucursal, Terminal.ACTIVA,
                        stock_inicial={
                            b.id: BILLETES_POR_DENOMINACION
                            for b in Billete.objects.filter(estado=True)
                        },
                    )
                    detalle = (
                        f'caja #{terminal.caja_id} abierta con {BILLETES_POR_DENOMINACION} '
                        f'billetes de cada denominación'
                    )
            self.stdout.write(f'  {nombre}: {detalle}')

    def _cargar_facturas_demo(self, usuario, cliente, metodo):
        """Operaciones exitosas de ejemplo, cada una con su factura emitida.

        Cada operación se identifica por su marca en ``observacion`` y cada
        factura por su transacción (la relación es uno a uno), así que volver
        a correr el comando no crea nada nuevo. Son datos de demostración: no
        mueven stock ni cuentas.
        """
        self.stdout.write(self.style.MIGRATE_HEADING('Operaciones y facturas de ejemplo:'))
        for tipo, codigo, cantidad in OPERACIONES_DEMO:
            moneda = Moneda.objects.filter(codigo=codigo).first()
            tasa = (
                moneda.tasas.filter(estado=True).order_by('-fecha_hora').first()
                if moneda is not None else None
            )
            if tasa is None:
                self.stdout.write(f'  {tipo} {codigo}: sin cotización vigente, se omite')
                continue

            marca = f'{MARCA_OPERACION_DEMO}: {tipo} {codigo}'
            transaccion = Transaccion.objects.filter(observacion=marca).first()
            creada = transaccion is None
            if creada:
                transaccion = Transaccion(
                    usuario=usuario, cliente=cliente, moneda=moneda, metodo_pago=metodo,
                    tipo=tipo, cantidad=cantidad, tasa_cambio=tasa.tasa_para(tipo),
                    modalidad='DIGITAL', observacion=marca,
                )
                transaccion.calcular_tasas_y_comisiones()
                transaccion.estado = 'EXITOSA'
                transaccion.save()
            factura = Factura.objects.filter(transaccion=transaccion).first()
            factura_creada = factura is None
            if factura_creada:
                factura = Factura(transaccion=transaccion)
                factura.generar()  # con su número correlativo, como las que emite el sistema
            self.stdout.write(
                f'  {tipo} {cantidad} {codigo}: operación '
                f'{"creada" if creada else "ya existía"}, factura #{factura.pk} '
                f'{"emitida" if factura_creada else "ya existía"}'
            )


def _limite(cliente):
    limite = cliente.limite_por_operacion
    if limite is None:
        return 'sin límite por operación'
    return f'límite por operación {banco.formatear_guaranies(limite)}'