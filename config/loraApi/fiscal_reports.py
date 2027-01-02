"""Tax reports for every branch, matching the "Tax Reports" page of the LoraPOS fiscalisation app.

Each branch's POSViewer uploads the receipts its fiscalisation app recorded. Totals are added up
here the same way the app does it (tax_reports_view.dart), for one branch or all of them.
"""
import csv
import io
import json
import secrets
from collections import defaultdict
from datetime import date, datetime, timezone as datetime_timezone
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import user_passes_test
from django.db import transaction
from django.db.models import Min, Q
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt

from .models import FiscalDevice, FiscalReceipt
from .views import branch_key_error, is_admin, pos_branch_names, retry_on_database_lock

MAX_UPLOAD_RECEIPTS = 1000
MAX_FLAGGED_SHOWN = 200
MAX_PDF_RECEIPTS = 3000
RECEIPTS_PER_PAGE = 50
ZERO = Decimal('0')


# ---------------------------------------------------------------- upload

def _text(value, limit):
    return str(value if value is not None else '').strip()[:limit]


def _number(value):
    """A finite decimal; missing values count as zero, like the app."""
    if value is None or value == '':
        return ZERO
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) >= Decimal('1e15'):
        raise ValueError('number out of range')
    return number


def _integer(value):
    number = int(value or 0)
    if abs(number) >= 2 ** 63:
        raise ValueError('number out of range')
    return number


def _dicts(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def parse_receipt(device, item):
    """A FiscalReceipt from one uploaded record, or None when it cannot be read."""
    try:
        received = parse_datetime(str(item.get('date') or ''))
        if received is None:
            return None
        day = item.get('fiscal_day_no')
        return FiscalReceipt(
            device=device,
            device_unknown=bool(item.get('device_unknown')),
            global_no=_integer(item.get('global_no')),
            receipt_date=received.replace(tzinfo=datetime_timezone.utc),
            invoice_no=_text(item.get('invoice_no'), 100),
            fiscal_day_no=None if day is None else int(day),
            receipt_id=_integer(item.get('receipt_id')),
            receipt_type=_text(item.get('type'), 30) or 'FiscalInvoice',
            currency=(_text(item.get('currency'), 10) or 'USD').upper(),
            total=_number(item.get('total')),
            taxes=[
                {
                    'code': _text(tax.get('code'), 10),
                    'percent': str(_number(tax.get('percent'))),
                    'tax': str(_number(tax.get('tax'))),
                    'sales': str(_number(tax.get('sales'))),
                }
                for tax in _dicts(item.get('taxes'))
            ],
            payments=[
                {'method': _text(payment.get('method'), 50) or 'Other', 'amount': str(_number(payment.get('amount')))}
                for payment in _dicts(item.get('payments'))
            ],
            errors=[
                {
                    'code': _text(error.get('code'), 50),
                    'color': _text(error.get('color'), 20),
                    'description': _text(error.get('description'), 500),
                }
                for error in _dicts(item.get('errors'))
            ],
            pending=bool(item.get('pending')),
        )
    except (TypeError, ValueError, OverflowError, InvalidOperation):
        return None


@csrf_exempt
@retry_on_database_lock
def upload_fiscal_receipts(request):
    """A branch sends its fiscal device details and any new or changed receipts."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    details = payload.get('device')
    items = payload.get('receipts')
    try:
        device_id = _integer(details.get('id')) if isinstance(details, dict) else 0
    except (TypeError, ValueError):
        device_id = 0
    if not branch or device_id <= 0 or not isinstance(items, list):
        return JsonResponse({'status': 'error', 'message': 'Branch, device and a receipts list are required.'}, status=400)
    if len(items) > MAX_UPLOAD_RECEIPTS:
        return JsonResponse({'status': 'error', 'message': f'Send at most {MAX_UPLOAD_RECEIPTS} receipts at a time.'}, status=400)
    denied = branch_key_error(request, branch)
    if denied:
        return denied

    with transaction.atomic():
        device, _ = FiscalDevice.objects.get_or_create(
            device_id=device_id, defaults={'branch': branch, 'sync_token': secrets.token_hex(8)},
        )
        if device.branch.strip().lower() != branch.lower():
            return JsonResponse({
                'status': 'error',
                'message': f'Fiscal device {device_id} already belongs to {device.branch}. If that is wrong, change its branch in Lora admin.',
            }, status=409)
        device.taxpayer_name = _text(details.get('taxpayer_name'), 255)
        device.taxpayer_tin = _text(details.get('taxpayer_tin'), 50)
        device.vat_number = _text(details.get('vat_number'), 50)
        device.serial_no = _text(details.get('serial_no'), 100)
        device.device_branch_name = _text(details.get('branch_name'), 255)
        device.last_upload_at = timezone.now()
        device.save()

        rows = {}
        rejected = 0
        for item in items:
            receipt = parse_receipt(device, item) if isinstance(item, dict) else None
            if receipt is None:
                rejected += 1
                continue
            rows[(receipt.global_no, receipt.receipt_date)] = receipt

        # Receipts without a device number are sent again when a branch changes device; keep the first copy.
        unknown = [key for key, receipt in rows.items() if receipt.device_unknown]
        if unknown:
            already = FiscalReceipt.objects.filter(
                device__branch__iexact=branch, device_unknown=True, global_no__in={key[0] for key in unknown},
            ).exclude(device=device).values_list('global_no', 'receipt_date')
            for key in already:
                rows.pop(key, None)

        FiscalReceipt.objects.bulk_create(
            rows.values(),
            batch_size=200,
            update_conflicts=True,
            unique_fields=['device', 'global_no', 'receipt_date'],
            update_fields=[
                'device_unknown', 'invoice_no', 'fiscal_day_no', 'receipt_id', 'receipt_type', 'currency',
                'total', 'taxes', 'payments', 'errors', 'pending',
            ],
        )
    return JsonResponse({'status': 'ok', 'sync_token': device.sync_token, 'saved': len(rows), 'rejected': rejected})


# ---------------------------------------------------------------- report

def _month(value):
    try:
        return datetime.strptime(str(value or '').strip(), '%Y-%m').date()
    except ValueError:
        return None


def _next_month(month):
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


def _start(month):
    return datetime(month.year, month.month, 1, tzinfo=datetime_timezone.utc)


class ReportFilter:
    """The months, branch and device picked on the page."""

    def __init__(self, query):
        this_month = timezone.localdate().replace(day=1)
        self.first = _month(query.get('from')) or this_month
        self.last = _month(query.get('to')) or self.first
        if self.last < self.first:
            self.first, self.last = self.last, self.first
        self.branch = str(query.get('branch', '')).strip()
        device = str(query.get('device', '')).strip()
        self.device_id = int(device) if device.isdecimal() and len(device) < 19 else None
        devices = FiscalDevice.objects.all()
        if self.branch:
            devices = devices.filter(branch__iexact=self.branch)
        if self.device_id is not None:
            devices = devices.filter(device_id=self.device_id)
        self.devices = {device.pk: device for device in devices}

    def all_months(self):
        return FiscalReceipt.objects.filter(device__in=list(self.devices))

    def receipts(self):
        return self.all_months().filter(
            receipt_date__gte=_start(self.first),
            receipt_date__lt=_start(_next_month(self.last)),
        ).order_by('receipt_date', 'global_no', 'pk')

    def found(self, query):
        """The chosen receipts, narrowed to an invoice or global number typed in the search box."""
        text = str(query.get('q', '')).strip()[:100]
        receipts = self.receipts()
        if not text:
            return receipts
        match = Q(invoice_no__icontains=text)
        if text.isdecimal() and len(text) < 19:
            match |= Q(global_no=int(text))
        return receipts.filter(match)

    @property
    def label(self):
        first, last = self.first.strftime('%b %Y'), self.last.strftime('%b %Y')
        return first if first == last else f'{first} - {last}'

    @property
    def scope(self):
        parts = [self.branch or 'All branches']
        if self.device_id is not None:
            parts.append(f'Device {self.device_id}')
        return ' - '.join(parts)

    def file_name(self, extension):
        name = self.branch or 'All_Branches'
        if self.device_id is not None:
            name += f'_{self.device_id}'
        safe = ''.join(char if char.isascii() and (char.isalnum() or char in '-_') else '_' for char in name)
        return f'Fiscal_Report_{safe}_{self.first:%Y-%m}_to_{self.last:%Y-%m}.{extension}'


def is_invalid(errors):
    """ZIMRA treats a receipt with a red error as invalid; other colours are warnings."""
    return any(error['color'].lower() == 'red' for error in errors)


# The lists of receipts that need a look, by the name used in ?status=.
RECEIPT_LISTS = {
    'invalid': lambda errors, pending: is_invalid(errors),
    'flagged': lambda errors, pending: bool(errors),
    'waiting': lambda errors, pending: pending,
}


def _totals():
    return {'invoices': 0, 'credit_notes': 0, 'invalid': 0, 'flagged': 0, 'pending': 0, 'total': ZERO, 'tax': ZERO}


def build_report(report_filter):
    """Add up the chosen receipts exactly as the app's _Report class does."""
    by_currency = defaultdict(_totals)
    by_branch = defaultdict(_totals)
    by_tax = defaultdict(lambda: {'lines': 0, 'tax': ZERO, 'sales': ZERO})
    by_month_tax = defaultdict(lambda: {'lines': 0, 'tax': ZERO, 'sales': ZERO})
    by_payment = defaultdict(lambda: ZERO)
    by_month = defaultdict(lambda: {'receipts': 0, 'total': ZERO, 'tax': ZERO})
    flagged = []
    flagged_count = 0
    fields = ('device_id', 'receipt_date', 'invoice_no', 'global_no', 'receipt_type', 'currency', 'total', 'taxes', 'payments', 'errors', 'pending')
    for device_pk, when, invoice_no, global_no, kind, currency, total, taxes, payments, errors, pending in (
        report_filter.receipts().values_list(*fields).iterator(chunk_size=2000)
    ):
        receipt_tax = ZERO
        month_key = when.strftime('%Y-%m')
        for tax in taxes:
            amount, sales = Decimal(tax['tax']), Decimal(tax['sales'])
            rate = (currency, tax['code'], Decimal(tax['percent']).quantize(Decimal('0.01')))
            for row in (by_tax[rate], by_month_tax[(month_key, *rate)]):
                row['lines'] += 1
                row['tax'] += amount
                row['sales'] += sales
            receipt_tax += amount
        for group in (by_currency[currency], by_branch[(device_pk, currency)]):
            group['credit_notes' if kind == 'CreditNote' else 'invoices'] += 1
            group['invalid'] += is_invalid(errors)
            group['flagged'] += bool(errors)
            group['pending'] += pending
            group['total'] += total
            group['tax'] += receipt_tax
        for payment in payments:
            by_payment[(currency, payment['method'])] += Decimal(payment['amount'])
        month = by_month[(month_key, currency)]
        month['receipts'] += 1
        month['total'] += total
        month['tax'] += receipt_tax
        if errors:
            flagged_count += 1
            if len(flagged) < MAX_FLAGGED_SHOWN:
                flagged.append({
                    'branch': report_filter.devices[device_pk].branch,
                    'date': when.strftime('%Y-%m-%d %H:%M'),
                    'invoice_no': invoice_no,
                    'global_no': global_no,
                    'errors': '; '.join(f"{error['code']} {error['description']}" for error in errors),
                })

    def branch_order(entry):
        device = report_filter.devices[entry[0][0]]
        return device.branch.lower(), device.device_id, entry[0][1]

    return {
        'currencies': [{'currency': key, **row} for key, row in sorted(by_currency.items())],
        'branches': [
            {'branch': report_filter.devices[pk].branch, 'device_id': report_filter.devices[pk].device_id, 'currency': currency, **row}
            for (pk, currency), row in sorted(by_branch.items(), key=branch_order)
        ],
        'taxes': [
            {'currency': currency, 'code': code, 'percent': percent, 'excl': row['sales'] - row['tax'], **row}
            for (currency, code, percent), row in sorted(by_tax.items())
        ],
        'payments': [{'currency': key[0], 'method': key[1], 'amount': amount} for key, amount in sorted(by_payment.items())],
        'months': [{'month': key[0], 'currency': key[1], **row} for key, row in sorted(by_month.items())],
        'month_taxes': [
            {'month': month, 'currency': currency, 'code': code, 'percent': percent, 'excl': row['sales'] - row['tax'], **row}
            for (month, currency, code, percent), row in sorted(by_month_tax.items())
        ],
        'flagged': flagged,
        'flagged_count': flagged_count,
    }


@user_passes_test(is_admin, login_url='/login/')
def tax_reports_page(request):
    response = render(request, 'loraApi/tax_reports.html')
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


@user_passes_test(is_admin, login_url='/login/')
def tax_report_api(request):
    report_filter = ReportFilter(request.GET)
    devices = list(FiscalDevice.objects.all())
    reporting = {device.branch.strip().lower() for device in devices}
    earliest = FiscalReceipt.objects.aggregate(first=Min('receipt_date'))['first']
    this_month = timezone.localdate().replace(day=1)
    month = min(earliest.date().replace(day=1), this_month) if earliest else this_month
    months = []
    while month <= this_month:
        months.append(month.strftime('%Y-%m'))
        month = _next_month(month)
    report = build_report(report_filter)
    del report['flagged'], report['flagged_count']  # the page lists these with tax_report_receipts
    return JsonResponse({
        'status': 'ok',
        'label': report_filter.label,
        'scope': report_filter.scope,
        'months': months[::-1],
        'devices': [
            {
                'device_id': device.device_id,
                'branch': device.branch,
                'taxpayer_name': device.taxpayer_name,
                'last_upload_at': device.last_upload_at.isoformat() if device.last_upload_at else None,
            }
            for device in devices
        ],
        'missing_branches': [name for name in pos_branch_names() if name.lower() not in reporting],
        'report': report,
    })


@user_passes_test(is_admin, login_url='/login/')
def tax_report_receipts(request):
    """One page of the receipts that are invalid, flagged or waiting, newest first."""
    status = request.GET.get('status') or 'invalid'
    if status not in RECEIPT_LISTS:
        return JsonResponse({'status': 'error', 'message': 'Unknown list.'}, status=400)
    report_filter = ReportFilter(request.GET)
    chosen = report_filter.found(request.GET)
    matches = {name: [] for name in RECEIPT_LISTS}
    # A JSON colour cannot be looked up the same way on every database, so it is read here.
    for pk, errors, pending in chosen.exclude(errors=[], pending=False).values_list('pk', 'errors', 'pending'):
        for name, belongs in RECEIPT_LISTS.items():
            if belongs(errors, pending):
                matches[name].append(pk)
    found = matches[status][::-1]
    pages = max(1, -(-len(found) // RECEIPTS_PER_PAGE))
    page = str(request.GET.get('page', ''))
    page = min(max(int(page), 1), pages) if page.isdecimal() and len(page) < 9 else 1
    wanted = found[(page - 1) * RECEIPTS_PER_PAGE:page * RECEIPTS_PER_PAGE]
    receipts = FiscalReceipt.objects.in_bulk(wanted)
    first, end = _start(report_filter.first), _start(_next_month(report_filter.last))
    other_months = sum(
        is_invalid(errors) for errors in
        report_filter.all_months().exclude(errors=[]).filter(Q(receipt_date__lt=first) | Q(receipt_date__gte=end)).values_list('errors', flat=True)
    )
    return JsonResponse({
        'status': 'ok',
        'counts': {name: len(rows) for name, rows in matches.items()},
        'invalid_other_months': other_months,
        'page': page,
        'pages': pages,
        'receipts': [
            {
                'branch': report_filter.devices[receipt.device_id].branch,
                'device_id': report_filter.devices[receipt.device_id].device_id,
                'date': receipt.receipt_date.strftime('%Y-%m-%d %H:%M'),
                'invoice_no': receipt.invoice_no,
                'global_no': receipt.global_no,
                'fiscal_day_no': receipt.fiscal_day_no,
                'receipt_id': receipt.receipt_id,
                'type': receipt.receipt_type,
                'currency': receipt.currency,
                'total': receipt.total,
                'tax': sum((Decimal(tax['tax']) for tax in receipt.taxes), ZERO),
                'pending': receipt.pending,
                'invalid': is_invalid(receipt.errors),
                'errors': receipt.errors,
            }
            for receipt in (receipts[pk] for pk in wanted if pk in receipts)
        ],
    })


class _Echo:
    def write(self, value):
        return value


def _cell(value):
    """Stop Excel running branch-supplied text as a formula; numbers are left alone."""
    text = str(value)
    return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text


@user_passes_test(is_admin, login_url='/login/')
def tax_report_csv(request):
    report_filter = ReportFilter(request.GET)
    belongs = RECEIPT_LISTS.get(request.GET.get('status'))

    def rows():
        writer = csv.writer(_Echo(), quoting=csv.QUOTE_ALL)
        # UTF-8 BOM so Excel opens it with the right encoding.
        yield '\ufeff' + writer.writerow([
            'Branch', 'Device ID', 'Date', 'Invoice No', 'Receipt Global No', 'Fiscal Day', 'Type', 'Currency', 'Receipt Total',
            'Tax Code', 'Tax %', 'Tax Amount', 'Sales Incl Tax', 'Payments', 'ZIMRA Receipt ID', 'Validation Errors', 'Waiting for ZIMRA', 'Invalid at ZIMRA',
        ])
        for receipt in report_filter.found(request.GET).iterator(chunk_size=2000):
            if belongs and not belongs(receipt.errors, receipt.pending):
                continue
            device = report_filter.devices[receipt.device_id]
            payments = defaultdict(lambda: ZERO)
            for payment in receipt.payments:
                payments[payment['method']] += Decimal(payment['amount'])
            paid = '; '.join(f'{method} {amount:.2f}' for method, amount in payments.items())
            errors = '; '.join(f"{error['code']} {error['description']}" for error in receipt.errors)
            for tax in receipt.taxes or [{'code': '', 'percent': '0', 'tax': '0', 'sales': '0'}]:
                yield writer.writerow([
                    _cell(device.branch), device.device_id, receipt.receipt_date.strftime('%Y-%m-%d %H:%M:%S'),
                    _cell(receipt.invoice_no), receipt.global_no,
                    '' if receipt.fiscal_day_no is None else receipt.fiscal_day_no,
                    _cell(receipt.receipt_type), _cell(receipt.currency), f'{receipt.total:.2f}', _cell(tax['code']),
                    f"{Decimal(tax['percent']):.2f}", f"{Decimal(tax['tax']):.2f}", f"{Decimal(tax['sales']):.2f}",
                    _cell(paid), receipt.receipt_id, _cell(errors), 'Yes' if receipt.pending else '',
                    'Yes' if is_invalid(receipt.errors) else '',
                ])

    response = StreamingHttpResponse(rows(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{request.GET['status'].title() + '_' if belongs else ''}{report_filter.file_name("csv")}"'
    return response


@user_passes_test(is_admin, login_url='/login/')
def tax_report_pdf(request):
    # Imported here so the rest of Lora still starts where reportlab is not installed.
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    report_filter = ReportFilter(request.GET)
    report = build_report(report_filter)
    navy = colors.HexColor('#0D1B2A')
    body = ParagraphStyle('body', fontName='Helvetica', fontSize=8, leading=10)
    right = ParagraphStyle('right', parent=body, alignment=2)
    title = ParagraphStyle('title', fontName='Helvetica-Bold', fontSize=11, leading=14, spaceBefore=12, spaceAfter=5)
    width = A4[0] - 56

    def money(value):
        return f'{value:,.2f}'

    def table(heading, headers, rows, sizes, numeric=()):
        """Names and errors wrap; everything else is plain text, which keeps long tables quick."""
        cells = [headers] + [
            [Paragraph(escape(cell), right if index in numeric else body) if len(cell) > 18 else cell for index, cell in enumerate(row)]
            for row in rows
        ]
        flowable = LongTable(cells, colWidths=[width * size / sum(sizes) for size in sizes], repeatRows=1)
        flowable.setStyle(TableStyle([
            ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold', 8),
            ('FONT', (0, 1), (-1, -1), 'Helvetica', 8),
            ('BACKGROUND', (0, 0), (-1, 0), navy),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#D5D5D5')),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 4),
            ('RIGHTPADDING', (0, 0), (-1, -1), 4),
            *[('ALIGN', (index, 0), (index, -1), 'RIGHT') for index in numeric],
        ]))
        return [Paragraph(escape(heading), title), flowable]

    story = [Spacer(1, 2)]
    story += table('Summary', ['Currency', 'Invoices', 'Credit notes', 'Invalid', 'Flagged', 'Net sales', 'VAT'], [
        [row['currency'], str(row['invoices']), str(row['credit_notes']), str(row['invalid']), str(row['flagged']), money(row['total']), money(row['tax'])]
        for row in report['currencies']
    ], [2, 2, 2, 2, 2, 3, 3], (1, 2, 3, 4, 5, 6))
    if len({row['device_id'] for row in report['branches']}) > 1:
        story += table('By branch', ['Branch', 'Device', 'Currency', 'Invoices', 'Credit notes', 'Net sales', 'VAT'], [
            [row['branch'], str(row['device_id']), row['currency'], str(row['invoices']), str(row['credit_notes']), money(row['total']), money(row['tax'])]
            for row in report['branches']
        ], [4, 2, 2, 2, 2, 3, 3], (3, 4, 5, 6))
    story += table('Totals by tax rate', ['Currency', 'Tax', 'Lines', 'Excl. tax', 'Tax', 'Incl. tax'], [
        [row['currency'], f"{row['code'] or '-'}  {row['percent']}%", str(row['lines']), money(row['excl']), money(row['tax']), money(row['sales'])]
        for row in report['taxes']
    ] + [
        [row['currency'], 'TOTAL', '', money(row['total'] - row['tax']), money(row['tax']), money(row['total'])]
        for row in report['currencies']
    ], [2, 3, 2, 3, 3, 3], (2, 3, 4, 5))
    story += table('By payment method', ['Currency', 'Method', 'Amount'], [
        [row['currency'], row['method'], money(row['amount'])] for row in report['payments']
    ], [2, 3, 3], (2,))
    story += table('By month', ['Month', 'Currency', 'Receipts', 'Total', 'VAT'], [
        [_month(row['month']).strftime('%b %Y'), row['currency'], str(row['receipts']), money(row['total']), money(row['tax'])]
        for row in report['months']
    ], [3, 2, 2, 3, 3], (2, 3, 4))
    story += table('Tax by month', ['Month', 'Currency', 'Tax', 'Lines', 'Excl. tax', 'Tax', 'Incl. tax'], [
        [_month(row['month']).strftime('%b %Y'), row['currency'], f"{row['code'] or '-'}  {row['percent']}%", str(row['lines']), money(row['excl']), money(row['tax']), money(row['sales'])]
        for row in report['month_taxes']
    ], [2.5, 2, 2.5, 2, 3, 3, 3], (3, 4, 5, 6))
    if report['flagged']:
        shown = len(report['flagged'])
        more = '' if shown == report['flagged_count'] else f' - first {shown}'
        story += table(f"Receipts flagged by ZIMRA ({report['flagged_count']}{more})", ['Date', 'Branch', 'Invoice', 'Global #', 'Errors'], [
            [row['date'], row['branch'], row['invoice_no'], str(row['global_no']), row['errors']] for row in report['flagged']
        ], [3, 3, 3, 2, 6], (3,))

    count = sum(row['invoices'] + row['credit_notes'] for row in report['currencies'])
    if count > MAX_PDF_RECEIPTS:
        story += [
            Paragraph(f'Receipts ({count:,})', title),
            Paragraph(f'The receipt list is left out above {MAX_PDF_RECEIPTS:,} receipts. Pick one branch or month, or export the CSV, which has every receipt.', body),
        ]
    elif count:
        kinds = {'CreditNote': 'Credit note', 'DebitNote': 'Debit note'}
        story += table(f'Receipts ({count:,})', ['Date', 'Branch', 'Invoice', 'Global #', 'Type', 'Cur.', 'Total', 'VAT'], [
            [
                receipt.receipt_date.strftime('%Y-%m-%d %H:%M'), report_filter.devices[receipt.device_id].branch, receipt.invoice_no,
                str(receipt.global_no), kinds.get(receipt.receipt_type, 'Invoice'), receipt.currency, money(receipt.total),
                money(sum((Decimal(tax['tax']) for tax in receipt.taxes), ZERO)),
            ]
            for receipt in report_filter.receipts()
        ], [3.2, 3, 2.6, 1.8, 2.2, 1.2, 2.4, 2], (3, 6, 7))

    devices = list(report_filter.devices.values())
    taxpayers = {(device.taxpayer_name, device.taxpayer_tin, device.vat_number) for device in devices}
    printed = timezone.now().strftime('%Y-%m-%d %H:%M')

    def decorate(canvas, document):
        canvas.saveState()
        top = A4[1] - 34
        canvas.setFont('Helvetica-Bold', 14)
        canvas.drawString(28, top, 'FISCALISATION REPORT')
        canvas.setFont('Helvetica', 8.5)
        canvas.drawString(28, top - 13, report_filter.label)
        canvas.drawRightString(A4[0] - 28, top - 24, report_filter.scope[:70])
        if len(taxpayers) == 1:
            name, tin, vat = next(iter(taxpayers))
            canvas.drawRightString(A4[0] - 28, top - 12, f'TIN {tin}' + (f'   VAT {vat}' if vat else ''))
            canvas.setFont('Helvetica-Bold', 9)
            canvas.drawRightString(A4[0] - 28, top, name[:55])
        canvas.setStrokeColor(navy)
        canvas.setLineWidth(1.5)
        canvas.line(28, top - 31, A4[0] - 28, top - 31)
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.grey)
        canvas.drawString(28, 18, f'Generated {printed} UTC - LoraPOS')
        canvas.drawRightString(A4[0] - 28, 18, f'Page {document.page}')
        canvas.restoreState()

    buffer = io.BytesIO()
    SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=28, rightMargin=28, topMargin=70, bottomMargin=34, title=f'Fiscalisation report {report_filter.label}',
    ).build(story, onFirstPage=decorate, onLaterPages=decorate)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{report_filter.file_name("pdf")}"'
    return response
