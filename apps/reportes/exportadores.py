"""apps/reportes/exportadores.py - exportación de reportes a CSV, Excel y PDF.

Un reporte se describe con ``Reporte``: un título, los filtros aplicados y una o más
``Seccion`` (cada una con sus columnas, sus filas y, si corresponde, una fila de total).
El mismo objeto se vuelca a los tres formatos, así el archivo coincide con lo que se ve en
pantalla. Los importes se escriben con formato local (``1.234.567`` y ``12,50``).
"""
import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from django.http import HttpResponse
from django.utils import timezone

FORMATOS = ('csv', 'excel', 'pdf')


@dataclass
class Seccion:
    titulo: str
    columnas: list
    filas: list
    total: list | None = None  # misma cantidad de celdas que ``columnas``
    # Índices de columnas numéricas que se alinean a la derecha / llevan formato de número.
    numericas: tuple = ()


@dataclass
class Reporte:
    titulo: str
    filtros: str
    secciones: list = field(default_factory=list)
    archivo: str = 'reporte'
    generado: datetime = field(default_factory=timezone.now)


def formatear(valor, decimales=None):
    """Texto de una celda: números con separador de miles ``.`` y decimal ``,``; fechas
    ``dd/mm/aaaa``; ``None`` vacío. ``decimales`` fuerza esa cantidad en los ``Decimal``."""
    if valor is None:
        return ''
    if isinstance(valor, datetime):
        return timezone.localtime(valor).strftime('%d/%m/%Y %H:%M') if timezone.is_aware(valor) \
            else valor.strftime('%d/%m/%Y %H:%M')
    if isinstance(valor, date):
        return valor.strftime('%d/%m/%Y')
    if isinstance(valor, (Decimal, float)):
        valor = Decimal(str(valor))
        if decimales is None:
            decimales = 0 if valor == valor.to_integral_value() else 2
        texto = f'{valor:,.{decimales}f}'
        return texto.replace(',', '_').replace('.', ',').replace('_', '.')
    if isinstance(valor, int) and not isinstance(valor, bool):
        return f'{valor:,}'.replace(',', '.')
    return str(valor)


def _nombre_archivo(reporte, extension):
    return f'{reporte.archivo}_{timezone.localtime(reporte.generado):%Y%m%d_%H%M}.{extension}'


def _a_csv(reporte):
    salida = io.StringIO()
    escritor = csv.writer(salida, delimiter=';')
    escritor.writerow([reporte.titulo])
    escritor.writerow([f'Filtros: {reporte.filtros}'])
    escritor.writerow([f'Generado: {formatear(reporte.generado)}'])
    for seccion in reporte.secciones:
        escritor.writerow([])
        escritor.writerow([seccion.titulo])
        escritor.writerow(seccion.columnas)
        for fila in seccion.filas:
            escritor.writerow([formatear(c) for c in fila])
        if seccion.total is not None:
            escritor.writerow([formatear(c) for c in seccion.total])
    # BOM para que Excel abra bien las tildes; ";" porque Excel en español separa por ese signo.
    respuesta = HttpResponse('\ufeff' + salida.getvalue(), content_type='text/csv; charset=utf-8')
    respuesta['Content-Disposition'] = f'attachment; filename="{_nombre_archivo(reporte, "csv")}"'
    return respuesta


def _a_excel(reporte):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    libro = Workbook()
    libro.remove(libro.active)
    negrita = Font(bold=True)
    cabecera = PatternFill('solid', fgColor='DDE3EA')
    nombres_usados = set()

    for seccion in reporte.secciones:
        nombre = ''.join(c for c in seccion.titulo if c not in '[]:*?/\\')[:31] or 'Reporte'
        base, n = nombre, 2
        while nombre in nombres_usados:
            nombre = f'{base[:28]}_{n}'
            n += 1
        nombres_usados.add(nombre)
        hoja = libro.create_sheet(nombre)

        hoja.append([reporte.titulo])
        hoja['A1'].font = Font(bold=True, size=14)
        hoja.append([f'Filtros: {reporte.filtros}'])
        hoja.append([f'Generado: {formatear(reporte.generado)}'])
        hoja.append([])
        hoja.append(seccion.columnas)
        fila_cabecera = hoja.max_row
        for celda in hoja[fila_cabecera]:
            celda.font = negrita
            celda.fill = cabecera
            celda.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

        def agregar(fila, en_negrita=False):
            hoja.append([_valor_excel(c) for c in fila])
            for i, celda in enumerate(hoja[hoja.max_row]):
                valor = fila[i]
                if isinstance(valor, Decimal):
                    celda.number_format = '#,##0' if valor == valor.to_integral_value() else '#,##0.00'
                elif isinstance(valor, int) and not isinstance(valor, bool):
                    celda.number_format = '#,##0'
                elif isinstance(valor, datetime):
                    celda.number_format = 'dd/mm/yyyy hh:mm'
                elif isinstance(valor, date):
                    celda.number_format = 'dd/mm/yyyy'
                if en_negrita:
                    celda.font = negrita

        for fila in seccion.filas:
            agregar(fila)
        if seccion.total is not None:
            agregar(seccion.total, en_negrita=True)

        for indice, columna in enumerate(seccion.columnas, start=1):
            ancho = max(
                [len(str(columna))]
                + [len(formatear(f[indice - 1])) for f in seccion.filas[:200] if indice - 1 < len(f)]
                + ([len(formatear(seccion.total[indice - 1]))] if seccion.total else [])
            )
            hoja.column_dimensions[get_column_letter(indice)].width = min(max(ancho + 2, 10), 45)
        hoja.freeze_panes = hoja.cell(row=fila_cabecera + 1, column=1)

    if not libro.sheetnames:
        libro.create_sheet('Reporte').append([reporte.titulo])
    buffer = io.BytesIO()
    libro.save(buffer)
    respuesta = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    respuesta['Content-Disposition'] = f'attachment; filename="{_nombre_archivo(reporte, "xlsx")}"'
    return respuesta


def _valor_excel(valor):
    """Las celdas de Excel no aceptan fechas con zona horaria."""
    if isinstance(valor, datetime) and timezone.is_aware(valor):
        return timezone.localtime(valor).replace(tzinfo=None)
    return valor


def _a_pdf(reporte):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    estilos = getSampleStyleSheet()
    celda = ParagraphStyle('celda', parent=estilos['BodyText'], fontSize=7.5, leading=9)
    celda_der = ParagraphStyle('celda_der', parent=celda, alignment=2)
    celda_neg = ParagraphStyle('celda_neg', parent=celda, fontName='Helvetica-Bold')
    celda_neg_der = ParagraphStyle('celda_neg_der', parent=celda_neg, alignment=2)
    cabecera = ParagraphStyle(
        'cabecera', parent=celda, fontName='Helvetica-Bold', textColor=colors.white, alignment=1
    )

    buffer = io.BytesIO()
    documento = SimpleDocTemplate(
        buffer, pagesize=landscape(A4), leftMargin=1.2 * cm, rightMargin=1.2 * cm,
        topMargin=1.2 * cm, bottomMargin=1.4 * cm, title=reporte.titulo,
    )

    def pie(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.grey)
        canvas.drawString(1.2 * cm, 0.7 * cm, f'GlobalExchange · {reporte.titulo}')
        canvas.drawRightString(landscape(A4)[0] - 1.2 * cm, 0.7 * cm, f'Página {doc.page}')
        canvas.restoreState()

    def texto(valor):
        # La tipografía estándar del PDF no tiene la flecha: se escribe como ">".
        return (
            formatear(valor).replace('→', '>').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        )

    elementos = [
        Paragraph(reporte.titulo, estilos['Title']),
        Paragraph(f'<b>Filtros:</b> {texto(reporte.filtros)}', estilos['Normal']),
        Paragraph(f'<b>Generado:</b> {formatear(reporte.generado)}', estilos['Normal']),
        Spacer(1, 0.4 * cm),
    ]
    ancho_util = landscape(A4)[0] - 2.4 * cm
    for seccion in reporte.secciones:
        elementos.append(Paragraph(seccion.titulo, estilos['Heading3']))
        if not seccion.filas and seccion.total is None:
            elementos += [Paragraph('Sin datos para los filtros elegidos.', estilos['Italic']), Spacer(1, 0.3 * cm)]
            continue
        filas = [[Paragraph(texto(c), cabecera) for c in seccion.columnas]]
        for fila in seccion.filas:
            filas.append([
                Paragraph(texto(c), celda_der if i in seccion.numericas else celda)
                for i, c in enumerate(fila)
            ])
        if seccion.total is not None:
            filas.append([
                Paragraph(texto(c), celda_neg_der if i in seccion.numericas else celda_neg)
                for i, c in enumerate(seccion.total)
            ])
        # Cada columna ocupa un ancho proporcional a su contenido (con un mínimo).
        pesos = [
            max(8, min(40, max(
                [len(str(c))] + [len(formatear(f[i])) for f in seccion.filas[:100] if i < len(f)]
                + ([len(formatear(seccion.total[i]))] if seccion.total else [])
            )))
            for i, c in enumerate(seccion.columnas)
        ]
        tabla = Table(filas, repeatRows=1, colWidths=[ancho_util * p / sum(pesos) for p in pesos])
        estilo = [
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2F4156')),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('GRID', (0, 0), (-1, -1), 0.25, colors.HexColor('#B8C2CC')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F3F6F9')]),
            ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]
        if seccion.total is not None:
            estilo.append(('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#DDE3EA')))
        tabla.setStyle(TableStyle(estilo))
        elementos += [tabla, Spacer(1, 0.4 * cm)]

    documento.build(elementos, onFirstPage=pie, onLaterPages=pie)
    respuesta = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    respuesta['Content-Disposition'] = f'attachment; filename="{_nombre_archivo(reporte, "pdf")}"'
    return respuesta


def exportar(reporte, formato):
    """``HttpResponse`` con el reporte en ``formato`` (``csv``, ``excel`` o ``pdf``)."""
    formato = (formato or '').lower()
    if formato == 'csv':
        return _a_csv(reporte)
    if formato == 'excel':
        return _a_excel(reporte)
    if formato == 'pdf':
        return _a_pdf(reporte)
    raise ValueError(f'Formato no soportado: {formato!r}')
