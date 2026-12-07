from decimal import Decimal
from django.db import models
from django.core.exceptions import ValidationError
from apps.usuarios.models import Cliente, Usuario
from apps.divisas.models import Moneda
from apps.transacciones.models import Transaccion


class Cuenta(models.Model):
    id = models.AutoField(primary_key=True)
    cliente = models.OneToOneField(Cliente, on_delete=models.CASCADE, related_name='cuenta')
    saldo = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    estado = models.BooleanField(default=True)
    fecha_creacion = models.DateField(auto_now_add=True)

    def consultar_saldo(self):
        return self.saldo

    def depositar(self, monto):
        if monto <= 0:
            raise ValidationError('El monto debe ser mayor a cero.')
        self.saldo += monto
        self.save()

    def retirar(self, monto):
        if monto <= 0:
            raise ValidationError('El monto debe ser mayor a cero.')
        if monto > self.saldo:
            raise ValidationError('Saldo insuficiente.')
        self.saldo -= monto
        self.save()

    def cambiar_estado(self, estado):
        self.estado = estado
        self.save()

    def __str__(self):
        return f'Cuenta {self.id}'


class Sucursal(models.Model):
    id = models.AutoField(primary_key=True)
    nombre = models.CharField(max_length=150)
    direccion = models.CharField(max_length=250)
    estado = models.BooleanField(default=True)

    def consultar_cajas(self):
        return self.cajas.all()

    def __str__(self):
        return self.nombre

    def activar(self):
        self.estado = True
        self.save()

    def desactivar(self):
        self.estado = False
        self.save()


class Caja(models.Model):
    id = models.AutoField(primary_key=True)
    sucursal = models.ForeignKey(Sucursal, on_delete=models.CASCADE, related_name='cajas')
    # RF106: cajero responsable de la caja (stock de billetes por caja/cajero).
    cajero = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, null=True, blank=True,
        related_name='cajas',
    )
    fecha_apertura = models.DateTimeField(null=True, blank=True)
    fecha_cierre = models.DateTimeField(null=True, blank=True)
    saldo_inicial = models.DecimalField(max_digits=15, decimal_places=2)
    saldo_actual = models.DecimalField(max_digits=15, decimal_places=2)
    estado = models.CharField(max_length=30, default='CERRADA')

    class Meta:
        constraints = [
            # Un cajero no puede tener dos cajas abiertas a la vez.
            models.UniqueConstraint(
                fields=['cajero'],
                condition=models.Q(estado='ABIERTA'),
                name='un_cajero_una_caja_abierta',
            )
        ]

    def clean(self):
        # El cajero debe estar asignado y activo en la sucursal de la caja.
        if self.cajero_id and self.sucursal_id:
            asignado = AsignacionCajero.objects.filter(
                sucursal_id=self.sucursal_id,
                usuario_id=self.cajero_id,
                estado=True,
            ).exists()
            if not asignado:
                raise ValidationError(
                    {'cajero': 'El cajero no está asignado a la sucursal de esta caja.'}
                )

    def validar_abierta(self):
        """Validación Tickets E4-196 y E4-197: Impide operar o anular sobre una caja cerrada."""
        if self.estado == 'CERRADA':
            raise ValidationError('La caja se encuentra cerrada.')

    def abrir(self):
        # La apertura de RF106 (fecha, carga inicial de billetes) pasa por
        # apps.caja.services.abrir_caja; este método queda por compatibilidad.
        self.estado = 'ABIERTA'
        self.save()

    def cerrar(self):
        self.estado = 'CERRADA'
        self.save()

    def calcular_saldo(self):
        return self.saldo_actual

    def __str__(self):
        return f'Caja #{self.id}'


class Terminal(models.Model):
    """Punto de autoservicio con caja e inventario de billetes propios."""

    ACTIVA = 'ACTIVA'
    INACTIVA = 'INACTIVA'
    MANTENIMIENTO = 'MANTENIMIENTO'
    ESTADOS = [
        (ACTIVA, 'Activa'),
        (INACTIVA, 'Inactiva'),
        (MANTENIMIENTO, 'Mantenimiento'),
    ]

    id = models.AutoField(primary_key=True)
    nombre = models.CharField(max_length=100, unique=True)
    sucursal = models.ForeignKey(
        Sucursal, on_delete=models.PROTECT, related_name='terminales'
    )
    estado = models.CharField(max_length=20, choices=ESTADOS, default=ACTIVA)
    caja = models.OneToOneField(
        Caja, on_delete=models.PROTECT, related_name='terminal'
    )

    def __str__(self):
        return self.nombre


class Billete(models.Model):
    """Catálogo de denominaciones por moneda (lo carga el administrador).

    El stock físico ya no vive acá sino en ``StockBillete``, por caja.
    """

    id = models.AutoField(primary_key=True)
    denominacion = models.DecimalField(max_digits=10, decimal_places=2)
    moneda = models.ForeignKey(Moneda, on_delete=models.PROTECT, related_name='billetes')
    estado = models.BooleanField(default=True)

    class Meta:
        ordering = ['moneda__codigo', 'denominacion']
        constraints = [
            models.UniqueConstraint(
                fields=['moneda', 'denominacion'],
                name='billete_moneda_denominacion_unica',
            )
        ]

    def activar(self):
        self.estado = True
        self.save()

    def desactivar(self):
        self.estado = False
        self.save()

    def __str__(self):
        return f'{self.moneda.codigo} {self.denominacion}'


class StockBillete(models.Model):
    """Cantidad de billetes de una denominación en una caja."""

    id = models.AutoField(primary_key=True)
    caja = models.ForeignKey(Caja, on_delete=models.CASCADE, related_name='stock_billetes')
    billete = models.ForeignKey(Billete, on_delete=models.PROTECT, related_name='stocks')
    cantidad = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['caja', 'billete'], name='stock_billete_unico')
        ]

    @property
    def subtotal(self):
        return self.billete.denominacion * self.cantidad

    def descontar(self, cantidad_a_descontar):
        """Ticket E4-197: Disminuye el stock físico. Lanza error si no hay suficiente."""
        if cantidad_a_descontar > self.cantidad:
            raise ValidationError(f'Stock insuficiente para el billete de {self.billete}.')
        self.cantidad -= cantidad_a_descontar
        self.save()

    def incrementar(self, cantidad_a_incrementar):
        """Tickets E4-194/E4-196: Aumenta el stock físico (usado al recibir billetes o anular)."""
        self.cantidad += cantidad_a_incrementar
        self.save()

    def __str__(self):
        return f'{self.caja} - {self.billete}: {self.cantidad}'


class MovimientoBillete(models.Model):
    """Entrada o salida de billetes de una caja. Lo crea
    ``apps.caja.services.registrar_movimientos_billetes``, que también
    actualiza el stock. La carga inicial de la apertura es una ENTRADA sin
    transacción."""

    TIPOS = [
        ('ENTRADA', 'Entrada'),
        ('SALIDA', 'Salida'),
    ]

    id = models.AutoField(primary_key=True)
    caja = models.ForeignKey(Caja, on_delete=models.CASCADE, related_name='movimientos_billetes')
    billete = models.ForeignKey(Billete, on_delete=models.PROTECT, related_name='movimientos')
    usuario = models.ForeignKey(
        Usuario,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='movimientos_billetes'
    )
    transaccion = models.ForeignKey(
        Transaccion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='movimientos_billetes'
    )
    tipo = models.CharField(max_length=20, choices=TIPOS)
    cantidad = models.IntegerField()
    fecha_hora = models.DateTimeField(auto_now_add=True)

    def validar_movimiento(self):
        return self.cantidad > 0

    @property
    def subtotal(self):
        """Importe del movimiento: denominación por cantidad de billetes."""
        return self.billete.denominacion * self.cantidad

    def __str__(self):
        return f'Movimiento #{self.id}'


class AsignacionCajero(models.Model):
    """Vincula un usuario cajero con una sucursal presencial (RF105, RF109).

    Reglas (E4-98): solo se asignan usuarios con rol ``cajero`` y una
    sucursal admite como máximo ``MAX_CAJEROS`` cajeros activos en paralelo.
    Desasignar es un borrado lógico (``estado=False``); reasignar es
    reactivar la fila existente con ``activar()``, que vuelve a validar.
    """

    MAX_CAJEROS = 2

    id = models.AutoField(primary_key=True)
    sucursal = models.ForeignKey(
        Sucursal, on_delete=models.CASCADE, related_name='asignaciones_cajero'
    )
    usuario = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, related_name='asignaciones_cajero'
    )
    estado = models.BooleanField('activa', default=True)
    fecha_asignacion = models.DateField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['sucursal', 'usuario'], name='asignacion_cajero_unica'
            )
        ]

    def clean(self):
        # Import local para no cargar DRF al registrar los modelos.
        from apps.usuarios.permissions import usuario_tiene_rol_cajero

        errores = {}
        if self.usuario_id and not usuario_tiene_rol_cajero(self.usuario):
            errores['usuario'] = 'Solo se pueden asignar usuarios con rol cajero.'
        if self.sucursal_id and self.estado:
            activos = AsignacionCajero.objects.filter(
                sucursal_id=self.sucursal_id, estado=True
            ).exclude(pk=self.pk)
            if activos.count() >= self.MAX_CAJEROS:
                errores['sucursal'] = (
                    f'La sucursal ya tiene {self.MAX_CAJEROS} cajeros asignados; '
                    'no se puede asignar un tercero.'
                )
        if errores:
            raise ValidationError(errores)

    def activar(self):
        self.estado = True
        self.full_clean()
        self.save()

    def desactivar(self):
        self.estado = False
        self.save()

    def __str__(self):
        return f'{self.usuario} - {self.sucursal}'


class Arqueo(models.Model):
    """Arqueo de caja (RF106): lo que el cajero contó contra lo que el
    sistema esperaba, por caja y moneda. No ajusta el stock."""

    id = models.AutoField(primary_key=True)
    caja = models.ForeignKey(Caja, on_delete=models.PROTECT, related_name='arqueos')
    cajero = models.ForeignKey(Usuario, on_delete=models.PROTECT, related_name='arqueos')
    moneda = models.ForeignKey(Moneda, on_delete=models.PROTECT, related_name='arqueos')
    fecha_hora = models.DateTimeField(auto_now_add=True)
    total_esperado = models.DecimalField(max_digits=15, decimal_places=2)
    total_contado = models.DecimalField(max_digits=15, decimal_places=2)
    diferencia = models.DecimalField(max_digits=15, decimal_places=2)  # contado - esperado

    class Meta:
        ordering = ['-fecha_hora']

    def __str__(self):
        return f'Arqueo #{self.id} - {self.caja} ({self.moneda.codigo})'


class DetalleArqueo(models.Model):
    id = models.AutoField(primary_key=True)
    arqueo = models.ForeignKey(Arqueo, on_delete=models.CASCADE, related_name='detalles')
    billete = models.ForeignKey(Billete, on_delete=models.PROTECT, related_name='detalles_arqueo')
    cantidad_esperada = models.PositiveIntegerField()
    cantidad_contada = models.PositiveIntegerField()

    @property
    def diferencia(self):
        return self.cantidad_contada - self.cantidad_esperada


class CierreCaja(models.Model):
    """Cierre de una caja (E4-100): foto del balance de la sesión que termina.

    Se crea con ``apps.caja.services.cerrar_caja`` y queda como historial: la
    caja se vuelve a abrir cada día, y el cierre guarda con cuánto abrió, qué
    recibió y entregó, y con qué terminó, por moneda.
    """

    id = models.AutoField(primary_key=True)
    caja = models.ForeignKey(Caja, on_delete=models.PROTECT, related_name='cierres')
    cajero = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, null=True, blank=True,
        related_name='cierres_de_su_caja',
    )
    cerrado_por = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, related_name='cierres_realizados',
    )
    fecha_apertura = models.DateTimeField(null=True, blank=True)
    fecha_cierre = models.DateTimeField()
    operaciones = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-fecha_cierre']

    def __str__(self):
        return f'Cierre #{self.id} - {self.caja}'


class DetalleCierre(models.Model):
    """Balance de una moneda en un cierre de caja.

    ``saldo_inicial`` incluye la carga inicial de la apertura; ``saldo_final``
    es lo que el sistema esperaba al cerrar. ``total_contado`` y ``diferencia``
    solo existen si el cajero contó esa moneda al cerrar (queda un arqueo).
    """

    id = models.AutoField(primary_key=True)
    cierre = models.ForeignKey(CierreCaja, on_delete=models.CASCADE, related_name='detalles')
    moneda = models.ForeignKey(Moneda, on_delete=models.PROTECT, related_name='detalles_cierre')
    saldo_inicial = models.DecimalField(max_digits=15, decimal_places=2)
    recibido = models.DecimalField(max_digits=15, decimal_places=2)
    entregado = models.DecimalField(max_digits=15, decimal_places=2)
    saldo_final = models.DecimalField(max_digits=15, decimal_places=2)
    total_contado = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    diferencia = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ['moneda__codigo']

    def __str__(self):
        return f'{self.cierre} - {self.moneda.codigo}'


class LimiteStock(models.Model):
    """Límites de stock de billetes de una moneda (RF107).

    Los configura el administrador, uno por moneda, y se aplican al stock de
    **cada** caja: el stock de una moneda en una caja es la suma de
    ``denominación × cantidad`` de sus billetes, en la propia moneda (no en
    guaraníes). Un límite vacío (``None``) significa "sin límite de ese lado".

    - ``BAJO``: el stock llegó al mínimo o quedó por debajo (``stock <= minimo``).
    - ``ALTO``: el stock llegó al máximo o lo superó (``stock >= maximo``).
    """

    NIVEL_BAJO = 'BAJO'
    NIVEL_ALTO = 'ALTO'

    id = models.AutoField(primary_key=True)
    moneda = models.OneToOneField(Moneda, on_delete=models.CASCADE, related_name='limite_stock')
    minimo = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    maximo = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ['moneda__codigo']
        verbose_name = 'límite de stock'
        verbose_name_plural = 'límites de stock'

    def clean(self):
        errores = {}
        if self.minimo is not None and self.minimo < 0:
            errores['minimo'] = 'El mínimo no puede ser negativo.'
        if self.maximo is not None and self.maximo <= 0:
            errores['maximo'] = 'El máximo tiene que ser mayor a cero.'
        if (
            self.minimo is not None and self.maximo is not None
            and self.minimo > self.maximo and 'minimo' not in errores
        ):
            errores['minimo'] = 'El mínimo no puede ser mayor que el máximo.'
        if errores:
            raise ValidationError(errores)

    def nivel(self, saldo):
        """``'BAJO'``, ``'ALTO'`` o ``None`` según el ``saldo`` (en la moneda)."""
        if self.minimo is not None and saldo <= self.minimo:
            return self.NIVEL_BAJO
        if self.maximo is not None and saldo >= self.maximo:
            return self.NIVEL_ALTO
        return None

    def __str__(self):
        return f'{self.moneda.codigo}: mínimo {self.minimo} / máximo {self.maximo}'

class SolicitudFondos(models.Model):
    """Pedido del cajero al administrador de más efectivo de una moneda.

    El cajero pide un monto por moneda (por ejemplo "USD 500"); el administrador
    decide con qué billetes lo cubre al enviarlo (``EnvioFondos``). Un pedido
    ``PENDIENTE`` pasa a ``ATENDIDA`` cuando el administrador envía los fondos, o
    a ``CANCELADA`` si el cajero lo retira.
    """

    PENDIENTE = 'PENDIENTE'
    ATENDIDA = 'ATENDIDA'
    CANCELADA = 'CANCELADA'
    ESTADOS = [
        (PENDIENTE, 'Pendiente'),
        (ATENDIDA, 'Atendida'),
        (CANCELADA, 'Cancelada'),
    ]

    id = models.AutoField(primary_key=True)
    caja = models.ForeignKey(Caja, on_delete=models.CASCADE, related_name='solicitudes_fondos')
    moneda = models.ForeignKey(Moneda, on_delete=models.PROTECT, related_name='solicitudes_fondos')
    monto = models.DecimalField(max_digits=15, decimal_places=2)
    solicitado_por = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, related_name='solicitudes_fondos'
    )
    nota = models.CharField(max_length=250, blank=True)
    estado = models.CharField(max_length=20, choices=ESTADOS, default=PENDIENTE)
    fecha_solicitud = models.DateTimeField(auto_now_add=True)
    fecha_resolucion = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-fecha_solicitud', '-id']
        verbose_name = 'solicitud de fondos'
        verbose_name_plural = 'solicitudes de fondos'

    def __str__(self):
        return f'Solicitud #{self.id}: {self.monto} {self.moneda.codigo}'


class EnvioFondos(models.Model):
    """Efectivo que el administrador envía a la caja de un cajero.

    La caja no recibe billetes por otro camino que no sea este: el envío queda
    ``ENVIADO`` (el dinero está en camino y todavía **no** cuenta como stock) hasta
    que el cajero cuenta los billetes y confirma la recepción (``RECIBIDO``). En
    ese momento el stock de la caja sube con lo que el cajero **contó**; si no
    coincide con lo enviado, la diferencia queda registrada en el detalle.
    """

    ENVIADO = 'ENVIADO'
    RECIBIDO = 'RECIBIDO'
    CANCELADO = 'CANCELADO'
    ESTADOS = [
        (ENVIADO, 'Enviado'),
        (RECIBIDO, 'Recibido'),
        (CANCELADO, 'Cancelado'),
    ]

    id = models.AutoField(primary_key=True)
    caja = models.ForeignKey(Caja, on_delete=models.CASCADE, related_name='envios_fondos')
    solicitud = models.ForeignKey(
        SolicitudFondos, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='envios',
    )
    enviado_por = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, related_name='envios_fondos_enviados'
    )
    fecha_envio = models.DateTimeField(auto_now_add=True)
    nota = models.CharField(max_length=250, blank=True)
    estado = models.CharField(max_length=20, choices=ESTADOS, default=ENVIADO)
    recibido_por = models.ForeignKey(
        Usuario, on_delete=models.PROTECT, null=True, blank=True,
        related_name='envios_fondos_recibidos',
    )
    fecha_recepcion = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-fecha_envio', '-id']
        verbose_name = 'envío de fondos'
        verbose_name_plural = 'envíos de fondos'

    @property
    def con_diferencia(self):
        """``True`` si el cajero contó algo distinto de lo que se envió."""
        return self.estado == self.RECIBIDO and any(d.diferencia for d in self.detalles.all())

    def totales(self, campo='cantidad_enviada'):
        """``{código de moneda: importe}`` del envío según ``cantidad_enviada`` o
        ``cantidad_contada`` (esta última, solo si ya se contó)."""
        totales = {}
        for d in self.detalles.all():
            cantidad = getattr(d, campo)
            if cantidad is None:
                continue
            codigo = d.billete.moneda.codigo
            totales[codigo] = totales.get(codigo, Decimal('0')) + d.billete.denominacion * cantidad
        return totales

    @property
    def total_enviado(self):
        return self.totales('cantidad_enviada')

    @property
    def total_contado(self):
        return self.totales('cantidad_contada')

    def __str__(self):
        return f'Envío de fondos #{self.id} a la caja #{self.caja_id}'


class DetalleEnvioFondos(models.Model):
    """Billetes de un envío, por denominación: lo que se mandó y lo que el cajero contó."""

    id = models.AutoField(primary_key=True)
    envio = models.ForeignKey(EnvioFondos, on_delete=models.CASCADE, related_name='detalles')
    billete = models.ForeignKey(Billete, on_delete=models.PROTECT, related_name='detalles_envio')
    cantidad_enviada = models.PositiveIntegerField()
    cantidad_contada = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['envio', 'billete'], name='un_detalle_por_billete_y_envio'),
        ]
        ordering = ['billete__moneda__codigo', '-billete__denominacion']

    @property
    def diferencia(self):
        """Contado menos enviado (0 mientras no se cuente)."""
        if self.cantidad_contada is None:
            return 0
        return self.cantidad_contada - self.cantidad_enviada

    def __str__(self):
        return f'{self.cantidad_enviada} × {self.billete}'
