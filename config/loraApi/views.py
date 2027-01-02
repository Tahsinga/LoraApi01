import hashlib
import hmac
import secrets
import json
import os
import time
import uuid
from pathlib import Path
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.forms import SetPasswordForm, UserCreationForm
from django.core.cache import cache
from django.db import OperationalError, ProgrammingError, close_old_connections, connection, transaction
from django.db.models import Count, BigIntegerField, Case, DateTimeField, F, IntegerField, Max, Min, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Cast, Coalesce, Substr
from django.http import FileResponse, JsonResponse, HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.gzip import gzip_page

from .models import PosViewerBranchUpdate, PosViewerRelease, BranchApiKey, BranchSaleLine, BranchSalesDay, SalesReportPrint, BranchCaseReport, BranchCaseSetting, BranchPosReport, BranchPosUser, BranchShift, PosUserCommand, ProductCaseLink, BranchHeartbeat, BranchProductRemoval, BranchVisibility, DeletedProductSighting, DeletionRecord, InvoiceReprintRequest, MainStockBalance, ProductCatalog, ProductDeletionRequest, ProductIdCounter, ProductRename, ProductRenameBranch, RenameIgnoredBranch, SalesReportRequest, SalesReportSchedule, StockMovement, StockTransfer
from .state_store import sync_users_to_state
from .branch_restore import MAIN_FALLBACK_SQL, build_restore_script

WHATSAPP_STOCK_BRANCHES = (
    'COMPLEX',
    'CROSS COUNTRY',
    'DZOVANI',
    'INVESTMENTS',
    'Mini Market',
    'PERFECT',
    'RUJEKO B',
    'SISK',
    'The Place',
    'VEES',
    'WEST',
    'YEUKAI',
    'ZBS',
)

"""
================================================================================
LORA POS RETURNS - DELETION TRIGGER SYSTEM
================================================================================

This API acts as a trigger mediator for invoice deletions across branch and main
.databases. It ensures consistent deletion of the SAME invoice across all systems.

FLOW:
1. Branch cancels invoice locally → Sends complete details to /api/branch-sync/ (POST)
2. Main cancels invoice → Sends complete details to /api/main-sync/ (POST)
3. API stores deletion trigger with all required fields (invoice, product_id, entry_no, branch)
4. Branch polls /api/branch-sync/?branch=X for pending deletions (GET)
5. Branch executes DELETE using exact field values from trigger
6. Branch confirms deletion → Sends to /api/confirm-deletion/ (POST)
7. API tracks completion

KEY: All deletion triggers include COMPLETE data needed for exact WHERE clause match:
- invoice (required)
- product_id (optional but recommended)
- entry_no (optional but recommended)
- branch (required)

This ensures the SAME invoice number that was cancelled is deleted with 100% accuracy.
================================================================================
"""

BRANCH_ONLINE_SECONDS = 300
CONNECTED_BRANCHES = {}
# Branch-only product removals handed to a branch PC per sync.
BRANCH_PRODUCT_REMOVAL_BATCH = 200
BRANCH_HEARTBEAT_DB_AVAILABLE = True
PRODUCT_SYNC_QUEUE = Lock()
PRODUCT_CACHE_VERSION_KEY = 'lora:product-cache-version'
PRODUCT_CACHE_SECONDS = 15


def invalidate_product_catalog_cache():
    version = cache.get(PRODUCT_CACHE_VERSION_KEY, 0)
    cache.set(PRODUCT_CACHE_VERSION_KEY, int(version) + 1, None)


def get_or_create_branch_catalog(branch, product_id, defaults):
    catalogs = list(
        ProductCatalog.objects.select_for_update()
        .filter(branch__iexact=branch, product_id=product_id)
        .order_by('-updated_at', '-pk')
    )
    if not catalogs:
        return ProductCatalog.objects.select_for_update().get_or_create(
            branch=branch,
            product_id=product_id,
            defaults=defaults,
        )

    catalog = next((item for item in catalogs if item.branch == branch), catalogs[0])
    for duplicate in catalogs:
        if duplicate.pk == catalog.pk:
            continue
        if duplicate.pending_stock_adjustment and not catalog.pending_stock_adjustment:
            catalog.pending_stock_adjustment = True
            catalog.pending_stock_quantity = duplicate.pending_stock_quantity
        if duplicate.pending_price_update and not catalog.pending_price_update:
            catalog.pending_price_update = True
            catalog.pending_selling_price = duplicate.pending_selling_price
        if duplicate.sold_quantity is not None and (
            catalog.sold_quantity is None or duplicate.sold_quantity > catalog.sold_quantity
        ):
            catalog.sold_quantity = duplicate.sold_quantity
        catalog.branch_confirmed = catalog.branch_confirmed or duplicate.branch_confirmed
        catalog.pending_product_creation = catalog.pending_product_creation or duplicate.pending_product_creation

    duplicate_ids = [item.pk for item in catalogs if item.pk != catalog.pk]
    if duplicate_ids:
        ProductCatalog.objects.filter(pk__in=duplicate_ids).delete()
    if catalog.branch != branch:
        catalog.branch = branch
    return catalog, False


def deleted_at_branch(branch):
    """The deletions in force at one branch.

    Branches that share products use the same numbering, so a deletion at one counts at
    all of them. A branch that keeps its own products can have a different product under
    the same number, so only deletions sent to that branch itself count there.
    """
    branch = str(branch or '').strip()
    active = ProductDeletionRequest.objects.exclude(status='restored').order_by()
    if branch.lower() in isolated_product_branches():
        return active.filter(branch__iexact=branch)
    return active.filter(Q(branch_only=False) | Q(branch__iexact=branch))


def without_deleted_products(rows):
    """Leave out catalog rows whose product is deleted at that row's own branch."""
    active = ProductDeletionRequest.objects.exclude(status='restored').order_by()
    isolated = isolated_product_branches()
    own_scope = isolated | {
        name.strip().lower()
        for name in active.filter(branch_only=True).values_list('branch', flat=True).distinct()
    }
    deleted = Q(product_id__in=active.filter(branch_only=False).values('product_id'))
    for branch in sorted(isolated):
        deleted &= ~Q(branch__iexact=branch)
    for branch in sorted(own_scope):
        deleted |= Q(branch__iexact=branch, product_id__in=active.filter(branch__iexact=branch).values('product_id'))
    return rows.exclude(deleted)


def sightings_still_deleted(sightings):
    """Only the sightings whose product is deleted at that branch, not just somewhere else."""
    sightings = list(sightings)
    product_ids = {item.product_id for item in sightings}
    deleted = {}
    for item in sightings:
        key = item.branch.strip().casefold()
        if key not in deleted:
            deleted[key] = set(
                deleted_at_branch(item.branch).filter(product_id__in=product_ids).values_list('product_id', flat=True)
            )
    return [item for item in sightings if item.product_id in deleted[item.branch.strip().casefold()]]


def deletion_scope(deletion):
    """'' for a deletion at the sharing branches, the branch name for a branch-only one."""
    return deletion.branch.strip().casefold() if deletion.branch_only else ''


AUTO_DELETE_USER = 'auto-sync'
AUTO_DELETE_COOLDOWN = timedelta(minutes=30)
AUTO_DELETE_MAX_ATTEMPTS = 3
AUTO_DELETE_SWEEP_KEY = 'lora:auto-delete-sightings'


def auto_delete_still_active_products(sightings=None, now=None):
    """Re-queue the deletion, automatically, where a branch POS still has a deleted product.

    A product deleted on the website is deleted at every branch. If a branch's
    stock snapshot still reports it as active (a DeletedProductSighting), queue
    the deletion for that branch again instead of waiting for someone to press
    "Delete at these branches". Skipped when:
      * a deletion is already pending there;
      * the branch's last deletion FAILED (needs a person: the page offers the
        manual button and shows the error);
      * the branch's last deletion changed in the last 30 minutes (its POS may
        not have applied it yet - avoids queueing the same deletion repeatedly);
      * a stock transfer for the product is still running at that branch;
      * the branch keeps its own products and nobody deleted a product of this name
        there by hand (same number, different product);
      * it was already sent automatically 3 times since anyone last deleted it
        by hand (the POS keeps reporting it: needs a person, not a loop).
    Returns the (branch, product_id) pairs that were queued.
    """
    now = now or timezone.now()
    if sightings is None:
        sightings = DeletedProductSighting.objects.all()
    ignored = ignored_rename_branches()
    sightings = sightings_still_deleted(item for item in sightings if item.branch.casefold() not in ignored)
    if not sightings:
        return []
    isolated = isolated_product_branches()

    product_ids = {item.product_id for item in sightings}
    requests_by_product = {}
    for item in ProductDeletionRequest.objects.filter(product_id__in=product_ids).order_by('-updated_at', '-pk'):
        requests_by_product.setdefault(item.product_id, []).append(item)
    busy = {
        (branch.casefold(), product_id)
        for branch, product_id in StockTransfer.objects.filter(
            product_id__in=product_ids,
            status__in=['pending', 'processing'],
        ).values_list('branch', 'product_id')
    }

    queued = []
    for sighting in sightings:
        active = [item for item in requests_by_product.get(sighting.product_id, []) if item.status != 'restored']
        if not active:
            continue  # restored, or never deleted
        key = (sighting.branch.casefold(), sighting.product_id)
        if key in busy:
            continue
        at_branch = [item for item in active if item.branch.casefold() == key[0]]
        if key[0].strip() in isolated:
            active = at_branch
            if not any(
                item.requested_by != AUTO_DELETE_USER and names_match(item.product_name, sighting.product_name)
                for item in at_branch
            ):
                continue
        else:
            active = [item for item in active if not item.branch_only] or at_branch
        if any(item.status == 'pending' for item in at_branch):
            continue
        latest = at_branch[0] if at_branch else None
        if latest is not None and (latest.status == 'failed' or latest.updated_at > now - AUTO_DELETE_COOLDOWN):
            continue
        if auto_delete_attempts(at_branch) >= AUTO_DELETE_MAX_ATTEMPTS:
            continue

        def first_known(field):
            for item in active:
                value = getattr(item, field)
                if value not in ('', None) and value != 0:
                    return value
            return getattr(active[0], field)

        deletion = ProductDeletionRequest.objects.create(
            branch=sighting.branch,
            product_id=sighting.product_id,
            product_name=sighting.product_name or first_known('product_name'),
            product_code=first_known('product_code'),
            barcode=first_known('barcode'),
            selling_price=first_known('selling_price'),
            tax_rate=first_known('tax_rate'),
            requested_by=AUTO_DELETE_USER,
            branch_only=active[0].branch_only,
        )
        requests_by_product.setdefault(sighting.product_id, []).insert(0, deletion)
        queued.append((sighting.branch, sighting.product_id))
    return queued


def auto_delete_attempts(requests_at_branch):
    """Automatic deletions sent to one branch since the last one a person made (newest first)."""
    count = 0
    for item in requests_at_branch:
        if item.requested_by != AUTO_DELETE_USER:
            break
        count += 1
    return count


def auto_delete_still_active_products_throttled():
    """Catch-up sweep over every sighting, at most once a minute."""
    if cache.add(AUTO_DELETE_SWEEP_KEY, 1, 60):
        try:
            with transaction.atomic():
                auto_delete_still_active_products()
        except (OperationalError, ProgrammingError):
            cache.delete(AUTO_DELETE_SWEEP_KEY)


def retry_on_database_lock(view_func):
    @wraps(view_func)
    def wrapped_view(request, *args, **kwargs):
        sync_lock = PRODUCT_SYNC_QUEUE if connection.vendor == 'sqlite' else nullcontext()
        with sync_lock:
            for attempt in range(5):
                try:
                    close_old_connections()
                    return view_func(request, *args, **kwargs)
                except OperationalError as error:
                    message = str(error).lower()
                    transient_error = any(
                        marker in message
                        for marker in (
                            'locked',
                            'server closed the connection',
                            'connection refused',
                            'connection is closed',
                            'terminating connection',
                        )
                    )
                    if not transient_error or attempt == 4:
                        raise
                    close_old_connections()
                    time.sleep(1.0 * (attempt + 1))

    return wrapped_view


def parse_since_param(request):
    """Return an aware datetime from ?since=, or None when absent/invalid."""
    since = parse_datetime(str(request.GET.get('since', '')).strip())
    if since is not None and timezone.is_naive(since):
        since = timezone.make_aware(since, timezone.get_current_timezone())
    return since


def whole_quantity(value):
    return value.quantize(Decimal('1'), rounding=ROUND_HALF_UP)


def names_match(first, second):
    return ' '.join(str(first or '').split()).casefold() == ' '.join(str(second or '').split()).casefold()


def pos_cost_price_from_snapshot(item):
    """Optional POS cost price on a stock snapshot item; None when missing or invalid.

    Builds before POSViewer 1.44 do not send it. Never raises, so a bad value cannot
    reject the whole stock sync.
    """
    if 'cost_price' not in item:
        return None
    try:
        cost_price = Decimal(str(item.get('cost_price'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (TypeError, ValueError, InvalidOperation):
        return None
    if cost_price < 0 or cost_price >= Decimal('10000000000000000'):
        return None
    return cost_price


def pos_tax_rate_from_snapshot(item):
    """Optional POS tax rate on a stock snapshot item; None when missing or invalid.

    Older POSViewer builds do not send it, and a bad value must never reject the
    whole stock sync, so this never raises.
    """
    if 'tax_rate' not in item:
        return None
    try:
        tax_rate = Decimal(str(item.get('tax_rate'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (TypeError, ValueError, InvalidOperation):
        return None
    if tax_rate < 0 or tax_rate > 100:
        return None
    return tax_rate


def cleanup_queues():
    """Keep deletion records available as a permanent cancellation history."""
    return None


def record_payload(record):
    return {
        'id': record.deletion_id,
        'branch': record.branch,
        'invoice': record.invoice,
        'product_id': record.product_id,
        'entry_no': record.entry_no,
        'action': record.action,
        'status': record.status,
        'timestamp': record.timestamp.timestamp(),
        'source': record.source,
        'deleted_from_main': record.deleted_from_main,
        'message': record.message,
        'deleted_rows': record.deleted_rows,
        'deleted_by': record.deleted_by,
        'confirmed_branch': record.confirmed_branch,
        'confirmation_timestamp': record.confirmation_timestamp.timestamp() if record.confirmation_timestamp else None,
    }


def report_payload(report):
    return {
        'id': report.request_id,
        'branch': report.branch,
        'report_date': report.report_date.isoformat(),
        'scheduled_at': report.scheduled_at.isoformat() if report.scheduled_at else None,
        'status': report.status,
        'requested_at': report.requested_at.timestamp(),
        'completed_at': report.completed_at.timestamp() if report.completed_at else None,
        'row_count': report.row_count,
        'error': report.error_message,
    }


def queue_due_sales_reports(branch_name=None):
    current_time = timezone.now()
    with transaction.atomic():
        if branch_name:
            schedules = SalesReportSchedule.objects.select_for_update().filter(branch__iexact=branch_name)
        else:
            schedules = SalesReportSchedule.objects.select_for_update().all()

        for schedule in schedules:
            try:
                local_now = current_time.astimezone(ZoneInfo(schedule.timezone))
            except (ZoneInfoNotFoundError, ValueError):
                continue

            local_date = local_now.date()
            if local_now.time().replace(tzinfo=None) < schedule.report_time or schedule.last_queued_date == local_date:
                continue

            report_id = f'REPORT_DAILY_{schedule.pk}_{local_date.isoformat()}'
            SalesReportRequest.objects.get_or_create(
                request_id=report_id,
                defaults={
                    'branch': schedule.branch,
                    'report_date': local_date,
                    'status': 'pending',
                    'requested_by': 'daily_schedule',
                },
            )
            schedule.last_queued_date = local_date
            schedule.save(update_fields=['last_queued_date', 'updated_at'])

        SalesReportRequest.objects.filter(
            status='scheduled',
            scheduled_at__lte=current_time,
        ).update(status='pending')


def transfer_payload(transfer):
    return {
        'id': transfer.transfer_id,
        'branch': transfer.branch,
        'product_id': transfer.product_id,
        'product_name': transfer.product_name,
        'quantity': str(transfer.quantity),
		'target_quantity': str(transfer.target_quantity) if transfer.target_quantity is not None else None,
        'status': transfer.status,
        'created_at': transfer.created_at.timestamp(),
        # Adjust-all commands: POSViewer 1.49+ uses the branch's live Quantum balance at the
        # moment it applies them, so sales made while the command waited are not undone.
        'live_balance': transfer.target_quantity is not None and transfer.transfer_id.startswith('STOCKTAKE_BULK_'),
        'repair_of': transfer.repair_of or None,
        **repair_details(transfer),
        'repair_amount': str(transfer.repair_amount) if transfer.repair_amount is not None else None,
    }


def repair_details(transfer):
    """What POSViewer needs to work out how much an earlier adjustment wrongly added back.

    repair_target: the number that adjustment set. repair_drift: branch balance minus movement
    balance when it was queued (null when the branch did not report a movement balance then).
    repair_earlier: earlier fix commands for the same adjustment, so nothing is taken off twice.
    """
    if not transfer.repair_of:
        return {'repair_since': None, 'repair_target': None, 'repair_drift': None, 'repair_earlier': []}
    original = StockTransfer.objects.filter(transfer_id=transfer.repair_of).first()
    if original is None:
        return {'repair_since': None, 'repair_target': None, 'repair_drift': None, 'repair_earlier': []}
    drift = None
    if original.before_branch_quantity is not None and original.before_movement_balance is not None:
        drift = original.before_branch_quantity - original.before_movement_balance
    earlier = list(StockTransfer.objects.filter(
        repair_of=original.transfer_id,
        status='completed',
    ).exclude(transfer_id=transfer.transfer_id).values_list('transfer_id', flat=True))
    return {
        'repair_since': original.created_at.isoformat(),
        'repair_target': str(original.target_quantity) if original.target_quantity is not None else None,
        'repair_drift': str(drift) if drift is not None else None,
        'repair_earlier': earlier,
    }


def product_payload(product):
    return {
        'branch': product.branch,
        'product_id': product.product_id,
        'product_name': product.product_name,
        'product_code': product.product_code,
        'barcode': product.barcode,
        'available_quantity': str(product.available_quantity),
        'selling_price': str(product.selling_price),
        'tax_rate': str(product.tax_rate),
        'cost_price': str(product.cost_price) if product.cost_price is not None else '',
    }


def sum_quantities(queryset):
    return Decimal(queryset.aggregate(total=Sum(Cast('quantity', IntegerField())))['total'] or 0)


def stock_summary_payload(product, branch):
    balance = MainStockBalance.objects.filter(product_id=product.product_id).first()
    today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_start = today_start + timedelta(days=1)
    received = sum_quantities(StockMovement.objects.filter(
        product_id=product.product_id,
        branch__iexact=branch,
        movement_type='received',
        created_at__gte=today_start,
        created_at__lt=tomorrow_start,
    ))
    sold = sum_quantities(StockMovement.objects.filter(
        product_id=product.product_id,
        branch__iexact=branch,
        movement_type='sold',
        created_at__gte=today_start,
        created_at__lt=tomorrow_start,
    ))
    sent = sum_quantities(StockTransfer.objects.filter(
        product_id=product.product_id,
        branch__iexact=branch,
        status__in=['pending', 'processing', 'completed'],
        target_quantity__isnull=True,
    ))
    available = product.available_quantity
    return {
        **product_payload(product),
        'main_quantity': str(balance.quantity if balance else Decimal('0')),
        'received_quantity': str(received),
        'sent_quantity': str(sent),
        'sold_quantity': str(sold),
        'available_quantity': str(available),
    }


@login_required(login_url='/login/')
@csrf_exempt
def index(request):
    """Browser dashboard for managing branch sale cancellations."""
    cleanup_queues()
    response = render(request, 'loraApi/dashboard.html', {
        'pending_count': DeletionRecord.objects.filter(status__in=['pending', 'processing']).count(),
        'processed_count': DeletionRecord.objects.filter(status='processed').count(),
    })
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


@login_required(login_url='/login/')
def main_stock(request):
    """Show the central stock adjustment and branch transfer page."""
    response = render(request, 'loraApi/main_stock.html')
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


@login_required(login_url='/login/')
def stock_transfer_history_page(request):
    branches = sorted(
        {
            branch.strip()
            for branch in StockTransfer.objects.exclude(branch__exact='').values_list('branch', flat=True).distinct()
            if branch.strip() and branch.strip().casefold() != 'main'
        },
        key=str.casefold,
    )
    selected_branch = request.GET.get('branch', '').strip()
    if selected_branch.casefold() not in {branch.casefold() for branch in branches}:
        selected_branch = ''
    response = render(request, 'loraApi/stock_transfer_history.html', {
        'branches': branches,
        'selected_branch': selected_branch,
    })
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


@login_required(login_url='/login/')
def product_stock_matrix(request):
    response = render(request, 'loraApi/product_stock_matrix.html')
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


# --------------------------------------------------------------------------
# Branch restore: rebuild a branch's Quantum POS stock from the cloud copy.
# --------------------------------------------------------------------------

def branch_restore_rows(branch):
    """What the cloud holds for one branch: active (not deleted) products and stock."""
    products = without_deleted_products(ProductCatalog.objects.filter(
        branch__iexact=branch,
        branch_confirmed=True,
        pending_product_creation=False,
    )).order_by('product_id')
    rows = []
    for product in products:
        price = product.selling_price
        if product.pending_price_update and product.pending_selling_price is not None:
            price = product.pending_selling_price  # the website price wins
        rows.append({
            'branch': product.branch,
            'product_id': product.product_id,
            'product_name': product.pending_product_name or product.product_name,
            'product_code': product.product_code,
            'barcode': product.barcode,
            'selling_price': price,
            'tax_rate': product.tax_rate,
            'quantity': product.available_quantity,
            'updated_at': product.updated_at,
        })
    return rows


def branch_restore_last_seen():
    try:
        return {item.branch.casefold(): item.last_seen for item in BranchHeartbeat.objects.only('branch', 'last_seen')}
    except ProgrammingError:
        return {}


@login_required(login_url='/login/')
def branch_restore_page(request):
    return render(request, 'loraApi/branch_restore.html')


@login_required(login_url='/login/')
def branch_restore_branches(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    last_seen = branch_restore_last_seen()
    hidden = hidden_main_stock_branches()
    totals = {}
    for row in without_deleted_products(ProductCatalog.objects.filter(
        branch_confirmed=True,
        pending_product_creation=False,
    ).exclude(branch__iexact='MAIN').exclude(branch='')).values('branch').annotate(
        products=Count('id'),
        units=Sum('available_quantity'),
        last_stock_update=Max('updated_at'),
    ):
        if row['branch'].strip().lower() in hidden:
            continue
        key = row['branch'].casefold()
        entry = totals.setdefault(key, {'branch': row['branch'], 'products': 0, 'units': Decimal('0'), 'last_stock_update': None})
        entry['products'] += row['products']
        entry['units'] += row['units'] or Decimal('0')
        if row['last_stock_update'] and (entry['last_stock_update'] is None or row['last_stock_update'] > entry['last_stock_update']):
            entry['last_stock_update'] = row['last_stock_update']

    user_counts = {}
    for row in BranchPosUser.objects.values('branch').annotate(count=Count('id')):
        key = row['branch'].strip().casefold()
        user_counts[key] = user_counts.get(key, 0) + row['count']

    branches = []
    for key, entry in sorted(totals.items()):
        seen = last_seen.get(key)
        branches.append({
            'branch': entry['branch'],
            'users': user_counts.get(key.strip(), 0),
            'products': entry['products'],
            'units': str(entry['units']),
            'last_seen': seen.isoformat() if seen else None,
            'last_stock_update': entry['last_stock_update'].isoformat() if entry['last_stock_update'] else None,
        })
    return JsonResponse({'status': 'ok', 'branches': branches})


def branch_restore_users(branch):
    """The branch's POS users as it last reported them, for the restore script."""
    return list(BranchPosUser.objects.filter(branch__iexact=branch.strip()).order_by('username').values(
        'username', 'real_name', 'is_active', 'is_admin', 'is_supervisor', 'user_branch', 'is_all_branches',
    ))


@login_required(login_url='/login/')
def branch_restore_script(request):
    # POST (from the page) carries the password for restored users, so it never sits in a URL.
    # GET still gives a stock-only script.
    if request.method not in ('GET', 'POST'):
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)

    data = request.POST if request.method == 'POST' else request.GET
    branch = str(data.get('branch', '')).strip()
    user_password = str(request.POST.get('user_password', '')) if request.method == 'POST' else ''
    if not branch or branch.casefold() == 'main':
        return JsonResponse({'status': 'error', 'message': 'Choose a branch to restore.'}, status=400)
    rows = branch_restore_rows(branch)
    if not rows:
        return JsonResponse({'status': 'error', 'message': 'The cloud has no products for that branch.'}, status=404)
    if len(rows[0]['branch']) > 50:
        return JsonResponse({'status': 'error', 'message': 'Branch names longer than 50 characters do not fit the Quantum database.'}, status=400)

    branch_name = rows[0]['branch']
    users = branch_restore_users(branch_name)
    if request.method == 'POST' and users and len(user_password) < 4:
        return JsonResponse({'status': 'error', 'message': 'Enter a password of at least 4 characters for the restored POS users.'}, status=400)
    if len(user_password) > 50:
        return JsonResponse({'status': 'error', 'message': 'Use a password of at most 50 characters.'}, status=400)
    seen = branch_restore_last_seen().get(branch_name.casefold())
    last_update = max(row['updated_at'] for row in rows)
    as_of = seen or last_update
    script = build_restore_script(
        branch_name,
        rows,
        source=f'Lora website (cloud database), requested by {request.user.get_username()}',
        generated_at=timezone.localtime().strftime('%Y-%m-%d %H:%M %Z'),
        stock_as_of=f"last branch sync {timezone.localtime(as_of).strftime('%Y-%m-%d %H:%M %Z')}",
        users=users,
        user_password=user_password,
    )
    safe_name = ''.join(char if char.isalnum() else '_' for char in branch_name).strip('_') or 'branch'
    response = HttpResponse(script, content_type='application/sql; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="restore_{safe_name}_{timezone.localtime().strftime("%Y%m%d_%H%M")}.sql"'
    response['Cache-Control'] = 'no-store'
    return response


@login_required(login_url='/login/')
def branch_restore_main_fallback(request):
    response = HttpResponse(MAIN_FALLBACK_SQL.read_text(encoding='utf-8'), content_type='application/sql; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="restore_branch_from_main.sql"'
    return response


def hidden_main_stock_branches():
    """Lower-cased names of branches the admin chose to hide from the main stock page."""
    try:
        return {
            name.strip().lower()
            for name in BranchVisibility.objects.filter(show_in_main_stock=False).values_list('branch', flat=True)
        }
    except (OperationalError, ProgrammingError):
        return set()


def exclude_hidden_branches(queryset, field='branch', hidden=None):
    """A queryset without the rows of branches hidden on the Settings page."""
    for name in (hidden if hidden is not None else hidden_main_stock_branches()):
        queryset = queryset.exclude(**{f'{field}__iexact': name})
    return queryset


def known_branch_names():
    """Every branch the system has seen: heartbeats, catalog rows and saved settings."""
    names = {}
    sources = [
        BranchHeartbeat.objects.values_list('branch', flat=True),
        ProductCatalog.objects.exclude(branch='').values_list('branch', flat=True).distinct(),
        BranchVisibility.objects.values_list('branch', flat=True),
    ]
    for source in sources:
        try:
            for name in source:
                cleaned = str(name or '').strip()
                if cleaned:
                    names.setdefault(cleaned.lower(), cleaned)
        except (OperationalError, ProgrammingError):
            continue
    for branch in CONNECTED_BRANCHES.values():
        cleaned = str(branch.get('name') or '').strip()
        if cleaned:
            names.setdefault(cleaned.lower(), cleaned)
    return sorted(names.values(), key=str.lower)


def isolated_product_branches():
    """Lower-cased names of branches whose products must stay at that branch only."""
    try:
        return {
            name.strip().lower()
            for name in BranchVisibility.objects.filter(share_products=False).values_list('branch', flat=True)
        }
    except (OperationalError, ProgrammingError):
        return set()


def products_shared_out_from(source_branch):
    """Products that came from source_branch and were copied to other branches.

    A product counts as the branch's own when its first catalog row is that branch's,
    and no sharing branch holds any stock of it, so stock elsewhere is never taken away.
    Other branches that keep their own products are left alone: the same number there
    can be a different product. Nothing is removed there, so their stock does not count.
    Returns {product_id: product_name} and the other-branch rows to deactivate.
    """
    source_key = source_branch.strip().lower()
    own_product_branches = isolated_product_branches()
    source_ids = set(ProductCatalog.objects.filter(branch__iexact=source_branch).values_list('product_id', flat=True))
    origin = {}
    names = {}
    stocked_elsewhere = set()
    targets = []
    rows = ProductCatalog.objects.filter(product_id__in=source_ids).order_by('id').values_list(
        'product_id', 'branch', 'product_name', 'available_quantity',
    )
    for product_id, branch, product_name, quantity in rows.iterator(chunk_size=5000):
        branch_key = branch.strip().lower()
        origin.setdefault(product_id, branch_key)
        if branch_key == source_key:
            names[product_id] = product_name
            continue
        if branch_key in own_product_branches:
            continue
        if quantity:
            stocked_elsewhere.add(product_id)
        if branch_key != 'main':
            targets.append((branch, product_id, product_name))
    own_ids = {
        product_id for product_id in source_ids
        if origin.get(product_id) == source_key and product_id not in stocked_elsewhere
    }
    return (
        {product_id: names.get(product_id, '') for product_id in own_ids},
        [target for target in targets if target[1] in own_ids],
    )


@login_required(login_url='/login/')
def branch_shared_products_api(request):
    """Preview, or queue, taking a non-sharing branch's products back from every other branch."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    action = str(payload.get('action', 'preview')).strip()
    if not branch or action not in ('preview', 'remove'):
        return JsonResponse({'status': 'error', 'message': 'Branch and action (preview or remove) are required.'}, status=400)

    products, targets = products_shared_out_from(branch)
    per_branch = {}
    for target_branch, _, _ in targets:
        per_branch[target_branch] = per_branch.get(target_branch, 0) + 1
    summary = {
        'status': 'ok',
        'branch': branch,
        'product_count': len(products),
        'removal_count': len(targets),
        'branches': [{'name': name, 'count': count} for name, count in sorted(per_branch.items(), key=lambda item: item[0].lower())],
        'sample': sorted(products.values(), key=str.lower)[:15],
    }
    if action == 'preview':
        return JsonResponse(summary)

    if branch.lower() not in isolated_product_branches():
        return JsonResponse({'status': 'error', 'message': f'Turn off product sharing for {branch} first.'}, status=400)
    password = str(payload.get('password', ''))
    if not password or not request.user.check_password(password):
        return JsonResponse({'status': 'error', 'message': 'Enter your password to confirm.'}, status=403)

    queued = 0
    with transaction.atomic():
        existing = {
            (row.branch.strip().lower(), row.product_id): row
            for row in BranchProductRemoval.objects.select_for_update().filter(
                product_id__in={target[1] for target in targets},
            )
        }
        new_rows = []
        retry_ids = []
        for target_branch, product_id, product_name in targets:
            current = existing.get((target_branch.strip().lower(), product_id))
            if current is None:
                new_rows.append(BranchProductRemoval(
                    branch=target_branch,
                    product_id=product_id,
                    product_name=product_name,
                    source_branch=branch,
                    requested_by=request.user.get_username(),
                ))
            elif current.status != 'pending':
                # Failed, or marked done while the website still lists the product there: send it again.
                retry_ids.append(current.pk)
            else:
                continue
            queued += 1
        for start in range(0, len(retry_ids), 1000):
            BranchProductRemoval.objects.filter(pk__in=retry_ids[start:start + 1000]).update(
                status='pending', error='', source_branch=branch, updated_at=timezone.now(),
            )
        BranchProductRemoval.objects.bulk_create(new_rows, batch_size=1000)
    summary['queued'] = queued
    return JsonResponse(summary)


@login_required(login_url='/login/')
def branch_settings_page(request):
    """Let staff choose which branches appear on the main stock page."""
    response = render(request, 'loraApi/branch_settings.html')
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


@login_required(login_url='/login/')
def branch_settings_api(request):
    if request.method == 'GET':
        hidden = hidden_main_stock_branches()
        online_before = timezone.now() - timedelta(seconds=BRANCH_ONLINE_SECONDS)
        try:
            online = {
                name.strip().lower()
                for name in BranchHeartbeat.objects.filter(last_seen__gt=online_before).values_list('branch', flat=True)
            }
        except (OperationalError, ProgrammingError):
            online = set()
        now = time.time()
        online |= {
            key for key, branch in CONNECTED_BRANCHES.items()
            if now - branch['last_seen'] <= BRANCH_ONLINE_SECONDS
        }
        isolated = isolated_product_branches()
        removal_counts = {}
        removal_errors = {}
        try:
            for row in BranchProductRemoval.objects.values('source_branch', 'status').annotate(total=Count('id')):
                removal_counts.setdefault(row['source_branch'].strip().lower(), {})[row['status']] = row['total']
            for row in BranchProductRemoval.objects.filter(status='failed').order_by().values(
                'source_branch', 'branch', 'error',
            ).annotate(total=Count('id')).order_by('-total', 'branch'):
                reasons = removal_errors.setdefault(row['source_branch'].strip().lower(), [])
                if len(reasons) < 5:
                    reasons.append({'branch': row['branch'], 'error': row['error'][:300], 'count': row['total']})
        except (OperationalError, ProgrammingError):
            pass
        keys = {key.branch.strip().lower(): key for key in BranchApiKey.objects.all()}
        branches = [
            {
                'name': name,
                'has_key': name.lower() in keys,
                'key_created_at': keys[name.lower()].created_at.isoformat() if name.lower() in keys else None,
                'key_created_by': keys[name.lower()].created_by if name.lower() in keys else '',
                'show_in_main_stock': name.lower() not in hidden,
                'share_products': name.lower() not in isolated,
                'online': name.lower() in online,
                'removals': {
                    status: removal_counts.get(name.lower(), {}).get(status, 0)
                    for status in ('pending', 'completed', 'failed')
                },
                'removal_errors': removal_errors.get(name.lower(), []),
            }
            for name in known_branch_names()
        ]
        return JsonResponse({'status': 'ok', 'branches': branches})

    if request.method == 'POST':
        try:
            payload = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
        branch = str(payload.get('branch', '')).strip()
        changes = {
            field: payload[field]
            for field in ('show_in_main_stock', 'share_products')
            if isinstance(payload.get(field), bool)
        }
        if not branch or not changes:
            return JsonResponse({'status': 'error', 'message': 'Branch and show_in_main_stock or share_products (true/false) are required.'}, status=400)
        setting = BranchVisibility.objects.filter(branch__iexact=branch).first()
        if setting is None:
            setting = BranchVisibility(branch=branch)
        for field, value in changes.items():
            setattr(setting, field, value)
        setting.save()
        return JsonResponse({
            'status': 'ok',
            'branch': setting.branch,
            'show_in_main_stock': setting.show_in_main_stock,
            'share_products': setting.share_products,
        })

    return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)


def catalog_product_names(product_ids):
    """Best known name for each product id, preferring the MAIN catalog row."""
    names = {}
    if not product_ids:
        return names
    rows = ProductCatalog.objects.filter(product_id__in=set(product_ids)).order_by(
        Case(When(branch__iexact='MAIN', then=0), default=1, output_field=IntegerField()),
        '-updated_at',
    ).values_list('product_id', 'product_name')
    for product_id, name in rows:
        if name and product_id not in names:
            names[product_id] = name
    return names


def case_link_payload(link):
    return {
        'child_product_id': link.child_product_id,
        'child_name': link.child_name,
        'parent_product_id': link.parent_product_id,
        'parent_name': link.parent_name,
        'case_qty': link.case_qty,
        'removed': link.removed,
        'updated_by': link.updated_by,
        'updated_at': link.updated_at.isoformat() if link.updated_at else None,
    }


def branch_link_state(settings, child_id, parent_id, case_qty):
    """Compare one branch's reported Quantum settings against the wanted link."""
    child = settings.get(child_id)
    parent = settings.get(parent_id)
    branch_parent = child.parent_product_id if child else 0
    branch_qty = parent.case_qty if parent else 0
    if branch_parent == parent_id and branch_qty == case_qty:
        state = 'applied'
    elif branch_parent == 0 and branch_qty == 0:
        state = 'missing'
    else:
        state = 'different'
    return {'state': state, 'parent_product_id': branch_parent, 'case_qty': branch_qty}


@login_required(login_url='/login/')
def case_links_page(request):
    """Set parent (case) and child products once for every branch."""
    response = render(request, 'loraApi/case_links.html')
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


@login_required(login_url='/login/')
@retry_on_database_lock
def case_links_api(request):
    if request.method == 'GET' and 'q' in request.GET:
        query = str(request.GET.get('q', '')).strip()
        if not query:
            return JsonResponse({'status': 'ok', 'products': []})
        filters = Q(product_name__icontains=query) | Q(product_code__icontains=query) | Q(barcode__icontains=query)
        if query.isdigit():
            filters |= Q(product_id=int(query))
        rows = ProductCatalog.objects.filter(filters, branch_confirmed=True).order_by(
            Case(When(branch__iexact='MAIN', then=0), default=1, output_field=IntegerField()),
            'product_name',
        ).values('product_id', 'product_name', 'product_code', 'barcode')[:300]
        products = {}
        for row in rows:
            products.setdefault(row['product_id'], row)
            if len(products) >= 25:
                break
        return JsonResponse({'status': 'ok', 'products': list(products.values())})

    if request.method == 'GET':
        reported_at = {report.branch.strip(): report.reported_at for report in BranchCaseReport.objects.all()}
        settings_by_branch = {name: {} for name in reported_at}
        for setting in BranchCaseSetting.objects.all():
            key = next((name for name in settings_by_branch if name.lower() == setting.branch.strip().lower()), setting.branch.strip())
            settings_by_branch.setdefault(key, {})[setting.product_id] = setting
        reported_branches = sorted(settings_by_branch, key=str.lower)
        branch_names = {name.lower(): name for name in known_branch_names()}
        for name in reported_branches:
            branch_names.setdefault(name.lower(), name)
        branches = [
            {
                'name': name,
                'reported': name in settings_by_branch,
                'reported_at': reported_at[name].isoformat() if name in reported_at else None,
            }
            for name in sorted(branch_names.values(), key=str.lower)
            if name.casefold() != 'main' and name.strip().lower() not in hidden_main_stock_branches()
        ]

        links = []
        lora_children = set()
        for link in ProductCaseLink.objects.filter(removed=False):
            lora_children.add(link.child_product_id)
            payload = case_link_payload(link)
            payload['source'] = 'lora'
            payload['branches'] = {
                name: branch_link_state(settings, link.child_product_id, link.parent_product_id, link.case_qty)
                for name, settings in settings_by_branch.items()
            }
            links.append(payload)

        # Links already set directly in a branch's Quantum but not (yet) managed by Lora.
        branch_only = {}
        for name, settings in settings_by_branch.items():
            for setting in settings.values():
                if setting.parent_product_id > 0 and setting.product_id not in lora_children:
                    branch_only.setdefault(setting.product_id, []).append((name, setting))
        name_lookup = catalog_product_names(
            [child_id for child_id in branch_only]
            + [setting.parent_product_id for rows in branch_only.values() for _, setting in rows]
        )
        for child_id, rows in branch_only.items():
            votes = {}
            for name, setting in rows:
                parent = settings_by_branch[name].get(setting.parent_product_id)
                key = (setting.parent_product_id, parent.case_qty if parent else 0)
                votes[key] = votes.get(key, 0) + 1
            parent_id, case_qty = max(votes, key=lambda key: (votes[key], key[1]))
            child_name = next((setting.product_name for _, setting in rows if setting.product_name), '')
            parent_setting = next(
                (settings_by_branch[name].get(parent_id) for name, _ in rows if settings_by_branch[name].get(parent_id)),
                None,
            )
            links.append({
                'child_product_id': child_id,
                'child_name': child_name or name_lookup.get(child_id, ''),
                'parent_product_id': parent_id,
                'parent_name': (parent_setting.product_name if parent_setting else '') or name_lookup.get(parent_id, ''),
                'case_qty': case_qty,
                'removed': False,
                'updated_by': '',
                'updated_at': None,
                'source': 'branch',
                'branches': {
                    name: branch_link_state(settings, child_id, parent_id, case_qty)
                    for name, settings in settings_by_branch.items()
                },
            })

        links.sort(key=lambda item: ((item['parent_name'] or '').lower(), (item['child_name'] or '').lower()))
        return JsonResponse({'status': 'ok', 'branches': branches, 'links': links})

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        action = str(payload.get('action', 'set')).strip().lower()
        child_id = int(payload.get('child_product_id'))
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'A child product is required.'}, status=400)
    username = request.user.get_username()

    if action == 'remove':
        link = ProductCaseLink.objects.filter(child_product_id=child_id).first()
        if link is None:
            # Branch-only link: record a removal so every branch clears it.
            names = catalog_product_names([child_id])
            link = ProductCaseLink(child_product_id=child_id, child_name=names.get(child_id, ''), parent_product_id=0)
        link.removed = True
        link.updated_by = username
        link.save()
        return JsonResponse({'status': 'ok', 'link': case_link_payload(link)})

    if action != 'set':
        return JsonResponse({'status': 'error', 'message': 'Unknown action.'}, status=400)

    try:
        parent_id = int(payload.get('parent_product_id'))
        case_qty = int(payload.get('case_qty'))
    except (TypeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Choose a parent product and enter a whole case quantity.'}, status=400)
    if child_id <= 0 or parent_id <= 0:
        return JsonResponse({'status': 'error', 'message': 'Choose both a child and a parent product.'}, status=400)
    if child_id == parent_id:
        return JsonResponse({'status': 'error', 'message': 'A product cannot be its own parent.'}, status=400)
    if case_qty < 1:
        return JsonResponse({'status': 'error', 'message': 'Case quantity must be at least 1.'}, status=400)

    active_parents = dict(ProductCaseLink.objects.filter(removed=False).values_list('child_product_id', 'parent_product_id'))
    active_parents[child_id] = parent_id
    seen = set()
    current = parent_id
    while current in active_parents and current not in seen:
        seen.add(current)
        current = active_parents[current]
        if current == child_id:
            return JsonResponse({'status': 'error', 'message': 'That link would make a loop: the parent is already inside this child.'}, status=400)

    names = catalog_product_names([child_id, parent_id])
    child_name = str(payload.get('child_name', '')).strip() or names.get(child_id, '')
    parent_name = str(payload.get('parent_name', '')).strip() or names.get(parent_id, '')
    with transaction.atomic():
        link, _ = ProductCaseLink.objects.select_for_update().get_or_create(
            child_product_id=child_id,
            defaults={'parent_product_id': parent_id},
        )
        link.child_name = child_name
        link.parent_product_id = parent_id
        link.parent_name = parent_name
        link.case_qty = case_qty
        link.removed = False
        link.updated_by = username
        link.save()
        # Quantum keeps one case quantity per parent, so siblings share it.
        siblings = ProductCaseLink.objects.filter(parent_product_id=parent_id, removed=False).exclude(pk=link.pk).exclude(case_qty=case_qty)
        sibling_count = siblings.update(case_qty=case_qty, updated_at=timezone.now())
    return JsonResponse({'status': 'ok', 'link': case_link_payload(link), 'siblings_updated': sibling_count})


@csrf_exempt
def branch_case_links(request):
    """Links the branch POS should write into Quantum's Products table."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    links = ProductCaseLink.objects.all()
    since = parse_datetime(str(request.GET.get('since', '')).strip())
    full_snapshot = since is None
    if not full_snapshot:
        if timezone.is_naive(since):
            since = timezone.make_aware(since, timezone.get_current_timezone())
        links = links.filter(updated_at__gte=since - timedelta(seconds=3))
    return JsonResponse({
        'status': 'ok',
        'full': full_snapshot,
        'links': [case_link_payload(link) for link in links.order_by('updated_at', 'pk')],
    })


@csrf_exempt
@retry_on_database_lock
def report_branch_case_settings(request):
    """A branch reports every product its Quantum has marked as a case, child or both."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    products = payload.get('products')
    if not branch or not isinstance(products, list):
        return JsonResponse({'status': 'error', 'message': 'Branch and a products list are required.'}, status=400)

    rows = {}
    for item in products:
        if not isinstance(item, dict):
            continue
        try:
            product_id = int(item.get('product_id'))
            is_case = int(item.get('is_case') or 0)
            case_qty = int(Decimal(str(item.get('case_qty') or 0)))
            parent_id = int(item.get('parent_product_id') or 0)
        except (TypeError, ValueError, InvalidOperation):
            continue
        if product_id <= 0:
            continue
        rows[product_id] = BranchCaseSetting(
            branch=branch,
            product_id=product_id,
            product_name=str(item.get('product_name', '')).strip()[:250],
            is_case=is_case,
            case_qty=case_qty,
            parent_product_id=max(parent_id, 0),
        )
    with transaction.atomic():
        BranchCaseSetting.objects.filter(branch__iexact=branch).delete()
        BranchCaseSetting.objects.bulk_create(rows.values(), batch_size=500)
        report = BranchCaseReport.objects.filter(branch__iexact=branch).first() or BranchCaseReport(branch=branch)
        report.save()
    return JsonResponse({'status': 'ok', 'branch': branch, 'saved': len(rows)})


def hash_branch_key(key):
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def branch_key_error(request, branch):
    """None when the request carries this branch's key, otherwise a 403 response."""
    sent = str(request.headers.get('X-Lora-Branch-Key', '')).strip()
    stored = BranchApiKey.objects.filter(branch__iexact=branch.strip()).first()
    if stored is None:
        return JsonResponse({'status': 'error', 'message': f'No branch key is set up for {branch}. Create one on the Lora Settings page and enter it in POSViewer.'}, status=403)
    if not sent or not hmac.compare_digest(hash_branch_key(sent), stored.key_hash):
        return JsonResponse({'status': 'error', 'message': 'Wrong or missing branch key.'}, status=403)
    return None


@login_required(login_url='/login/')
def branch_key_api(request):
    """Create (or replace) a branch's key. The key is returned once and only its hash is kept."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = {name.lower(): name for name in known_branch_names()}.get(str(payload.get('branch', '')).strip().lower())
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Choose a branch from the list.'}, status=400)
    key = secrets.token_urlsafe(24)
    record = BranchApiKey.objects.filter(branch__iexact=branch).first() or BranchApiKey(branch=branch)
    record.key_hash = hash_branch_key(key)
    record.created_by = request.user.get_username()
    record.save()
    return JsonResponse({'status': 'ok', 'branch': branch, 'key': key})


@login_required(login_url='/login/')
def deleted_products_page(request):
    return render(request, 'loraApi/deleted_products.html')


@login_required(login_url='/login/')
def renamed_products_page(request):
    return render(request, 'loraApi/renamed_products.html')


@login_required(login_url='/login/')
def product_movement_history(request):
    """Show the searchable, date-filtered stock movement audit page."""
    return render(request, 'loraApi/product_movements.html')


@login_required(login_url='/login/')
def movement_adjustments_page(request):
    return render(request, 'loraApi/movement_adjustments.html')


@login_required(login_url='/login/')
def bandwidth_usage(request):
    """Show browser-local API response bandwidth totals."""
    return render(request, 'loraApi/bandwidth.html')


@login_required(login_url='/login/')
@csrf_exempt
def cancellation_history(request):
    """Show the saved cancellation history page."""
    return render(request, 'loraApi/history.html')


@login_required(login_url='/login/')
@csrf_exempt
def cancellation_history_api(request):
    """Return cancellation requests in newest-first order."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    branch = request.GET.get('branch', '').strip()
    invoice = request.GET.get('invoice', '').strip()
    hidden = hidden_main_stock_branches()
    query = exclude_hidden_branches(DeletionRecord.objects.filter(status__in=['pending', 'processing', 'processed']), hidden=hidden)
    if branch:
        query = query.filter(branch__icontains=branch)
    if invoice:
        query = query.filter(invoice__icontains=invoice)

    records = list(query.order_by('-confirmation_timestamp', '-timestamp')[:500])
    branches = list(
        exclude_hidden_branches(DeletionRecord.objects.filter(status__in=['pending', 'processing', 'processed']), hidden=hidden)
        .exclude(branch='')
        .values_list('branch', flat=True)
        .distinct()
        .order_by('branch')
    )
    return JsonResponse({
        'status': 'ok',
        'count': len(records),
        'branches': branches,
        'cancellations': [
            {
                'id': record.deletion_id,
                'invoice': record.invoice,
                'branch': record.confirmed_branch or record.branch,
                'product_id': record.product_id,
                'entry_no': record.entry_no,
                'cancelled_at': (record.confirmation_timestamp or record.timestamp).isoformat(),
                'deleted_rows': record.deleted_rows,
                'deleted_by': record.deleted_by or 'Not reported',
                'source': record.source,
                'status': record.status,
                'message': record.message,
                'products': json.loads(record.receipt_products or '[]'),
                'total': str(record.receipt_total) if record.receipt_total is not None else '0.00',
            }
            for record in records
        ],
    })


def is_admin(user):
    return user.is_authenticated and user.is_superuser


@user_passes_test(is_admin, login_url='/login/')
def user_management(request):
    User = get_user_model()
    message = ''
    error = ''

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create':
            form = UserCreationForm(request.POST)
            if form.is_valid():
                password = form.cleaned_data['password1']
                user = form.save()
                user.is_staff = True
                user.is_superuser = False
                user.save(update_fields=['is_staff', 'is_superuser'])
                sync_users_to_state({user.username: password})
                message = f'User {user.username} was created.'
            else:
                error = ' '.join(
                    message for messages in form.errors.values() for message in messages
                )
        elif action == 'change_password':
            try:
                user = User.objects.get(pk=request.POST.get('user_id'))
            except User.DoesNotExist:
                error = 'User not found.'
            else:
                form = SetPasswordForm(user, request.POST)
                if form.is_valid():
                    password = form.cleaned_data['new_password1']
                    form.save()
                    sync_users_to_state({user.username: password})
                    if user == request.user:
                        update_session_auth_hash(request, user)
                    message = f'Password changed for {user.username}.'
                else:
                    error = 'Password change failed. Use matching passwords and meet the password rules.'
        elif action == 'delete':
            try:
                user = User.objects.get(pk=request.POST.get('user_id'))
            except User.DoesNotExist:
                error = 'User not found.'
            else:
                if user == request.user:
                    error = 'The active Admin account cannot be deleted.'
                else:
                    username = user.username
                    user.delete()
                    sync_users_to_state()
                    message = f'User {username} was deleted.'

    users = User.objects.order_by('username')
    if request.method == 'POST' and request.headers.get('X-Requested-With') == 'fetch':
        # The page saves without reloading: send the result and the new list.
        return JsonResponse({
            'status': 'error' if error else 'ok',
            'message': error or message,
            'users': [
                {'id': user.pk, 'username': user.username, 'is_superuser': user.is_superuser, 'is_me': user == request.user}
                for user in users
            ],
        }, status=400 if error else 200)
    return render(request, 'loraApi/users.html', {
        'users': users,
        'message': message,
        'error': error,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def cancel_sale(request):
    """Queue a sale cancellation requested from the browser dashboard."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    invoice = str(payload.get('invoice', '')).strip()
    branch = str(payload.get('branch', '')).strip()
    product_id = payload.get('product_id')

    if not invoice or not branch:
        return JsonResponse({'status': 'error', 'message': 'Invoice and branch are required.'}, status=400)

    deletion_id = f"WEB_{branch}_{invoice}_{int(time.time()*1000)}"
    deletion_record = DeletionRecord.objects.create(
        deletion_id=deletion_id,
        branch=branch,
        invoice=invoice,
        product_id=product_id,
        entry_no='',
        action='cancel_invoice',
        status='pending',
        source='web_dashboard',
        deleted_by=request.user.get_username(),
        message=f'Web cancellation requested for invoice {invoice} at {branch}',
    )

    return JsonResponse({'status': 'accepted', 'message': f'Cancellation queued for invoice {invoice}.', 'deletion_id': deletion_record.deletion_id}, status=202)


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def request_sales_report(request):
    """Queue a Movement sales report for printing on a connected branch PC."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    requested_branches = payload.get('branches')
    if requested_branches is None:
        requested_branches = [payload.get('branch', '')]
    if not isinstance(requested_branches, list):
        requested_branches = [requested_branches]

    branches = [str(branch).strip() for branch in requested_branches if str(branch).strip()]
    if payload.get('all_branches'):
        branches = [branch['name'] for branch in CONNECTED_BRANCHES.values()]
    branches = sorted(set(branches), key=str.casefold)
    report_date = parse_date(str(payload.get('report_date', '')).strip())
    scheduled_at_value = payload.get('scheduled_at')
    scheduled_at = parse_datetime(str(scheduled_at_value)) if scheduled_at_value else None
    if scheduled_at_value and (scheduled_at is None or timezone.is_naive(scheduled_at)):
        return JsonResponse({'status': 'error', 'message': 'Choose a valid local print time.'}, status=400)
    if scheduled_at and scheduled_at <= timezone.now():
        return JsonResponse({'status': 'error', 'message': 'Print time must be in the future.'}, status=400)
    if not branches or report_date is None:
        return JsonResponse({'status': 'error', 'message': 'Select at least one branch and a valid report date.'}, status=400)

    reports = []
    for index, branch in enumerate(branches):
        request_id = f"REPORT_{branch}_{report_date.isoformat()}_{int(time.time() * 1000)}_{index}"
        reports.append(SalesReportRequest.objects.create(
            request_id=request_id,
            branch=branch,
            report_date=report_date,
            scheduled_at=scheduled_at,
            status='scheduled' if scheduled_at else 'pending',
            requested_by=request.user.get_username(),
        ))
    return JsonResponse({
        'status': 'accepted',
        'message': (
            f'Sales reports scheduled for {len(reports)} branch(es) at {timezone.localtime(scheduled_at).strftime("%Y-%m-%d %H:%M")}.'
            if scheduled_at else f'Sales reports queued for {len(reports)} branch(es) on {report_date.isoformat()}.'
        ),
        'reports': [report_payload(report) for report in reports],
    }, status=202)


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def sales_report_schedules(request):
    if request.method == 'GET':
        schedules = SalesReportSchedule.objects.all()
        return JsonResponse({
            'status': 'ok',
            'schedules': [
                {
                    'branch': schedule.branch,
                    'time': schedule.report_time.strftime('%H:%M'),
                    'timezone': schedule.timezone,
                }
                for schedule in schedules
            ],
        })

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    schedule_rows = payload.get('schedules')
    if not isinstance(schedule_rows, list):
        return JsonResponse({'status': 'error', 'message': 'Schedules must be a list.'}, status=400)

    normalized_schedules = {}
    for row in schedule_rows:
        branch = str(row.get('branch', '')).strip() if isinstance(row, dict) else ''
        report_time = parse_time(str(row.get('time', '')).strip()) if isinstance(row, dict) else None
        time_zone = str(row.get('timezone', '')).strip() if isinstance(row, dict) else ''
        if not branch or report_time is None or report_time.tzinfo is not None or not time_zone:
            return JsonResponse({'status': 'error', 'message': 'Each schedule needs a branch, local time, and timezone.'}, status=400)
        try:
            ZoneInfo(time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            return JsonResponse({'status': 'error', 'message': f'Unknown timezone for {branch}.'}, status=400)
        branch_key = branch.casefold()
        if branch_key in normalized_schedules:
            return JsonResponse({'status': 'error', 'message': f'{branch} is listed more than once.'}, status=400)
        normalized_schedules[branch_key] = (branch, report_time, time_zone)

    with transaction.atomic():
        for branch, report_time, time_zone in normalized_schedules.values():
            schedule = SalesReportSchedule.objects.filter(branch__iexact=branch).first()
            if schedule is None:
                SalesReportSchedule.objects.create(
                    branch=branch,
                    report_time=report_time,
                    timezone=time_zone,
                )
            else:
                schedule.branch = branch
                schedule.report_time = report_time
                schedule.timezone = time_zone
                schedule.save(update_fields=['branch', 'report_time', 'timezone', 'updated_at'])

        for schedule in SalesReportSchedule.objects.all():
            if schedule.branch.casefold() not in normalized_schedules:
                schedule.delete()

    return JsonResponse({
        'status': 'ok',
        'message': f'Daily print times saved for {len(normalized_schedules)} branch(es).',
        'count': len(normalized_schedules),
    })


@login_required(login_url='/login/')
@csrf_exempt
def request_invoice_reprint(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
        invoice = str(payload.get('invoice', '')).strip()
        branch = str(payload.get('branch', '')).strip()
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    if not invoice or not branch:
        return JsonResponse({'status': 'error', 'message': 'Invoice number and branch are required.'}, status=400)
    request_id = f"REPRINT_{branch}_{invoice}_{int(time.time() * 1000)}"
    reprint = InvoiceReprintRequest.objects.create(
        request_id=request_id,
        branch=branch,
        invoice=invoice,
        requested_by=request.user.get_username(),
    )
    return JsonResponse({'status': 'accepted', 'message': f'Invoice {invoice} reprint queued for {branch}.', 'request_id': reprint.request_id}, status=202)


@csrf_exempt
@retry_on_database_lock
def complete_invoice_reprint(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
        request_id = str(payload.get('request_id', '')).strip()
        success = bool(payload.get('success'))
        error = str(payload.get('error', '')).strip()
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    if not request_id:
        return JsonResponse({'status': 'error', 'message': 'Reprint request ID is required.'}, status=400)
    updated = InvoiceReprintRequest.objects.filter(request_id=request_id).update(
        status='completed' if success else 'failed',
        completed_at=timezone.now(),
        error_message=error,
    )
    if not updated:
        return JsonResponse({'status': 'error', 'message': 'Reprint request was not found.'}, status=404)
    return JsonResponse({'status': 'ok', 'success': success})


STOCKTAKE_REFERENCE_REQUIRED = 'Enter a reference: why this stock take is being done.'


def stocktake_reference(payload):
    """The reason typed for a stock take, trimmed to fit the column ('' when missing)."""
    value = payload.get('reference', '') if isinstance(payload, dict) else ''
    return ' '.join(str(value or '').split())[:255]


@login_required(login_url='/login/')
@csrf_exempt
def adjust_main_stock(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        product_id = int(payload.get('product_id'))
        product_name = str(payload.get('product_name', '')).strip()
        branch = str(payload.get('branch', '')).strip()
        quantity = Decimal(str(payload.get('quantity')))
        reference = stocktake_reference(payload)
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Product ID and quantity are required.'}, status=400)

    if product_id <= 0 or not product_name or not branch or quantity < 0 or quantity != whole_quantity(quantity):
        return JsonResponse({'status': 'error', 'message': 'Product, branch, and a non-negative whole-number stock value are required.'}, status=400)
    if not reference:
        return JsonResponse({'status': 'error', 'message': STOCKTAKE_REFERENCE_REQUIRED}, status=400)

    for attempt in range(3):
        try:
            with transaction.atomic():
                catalog = ProductCatalog.objects.select_for_update().filter(
                    branch__iexact=branch,
                    product_id=product_id,
                ).first()
                if catalog is None:
                    return JsonResponse({'status': 'error', 'message': 'The product was not found for the selected branch.'}, status=404)
                balance, _ = MainStockBalance.objects.select_for_update().get_or_create(product_id=product_id)
                balance.product_name = product_name
                balance.quantity = quantity
                balance.save(update_fields=['product_name', 'quantity', 'updated_at'])
                StockTransfer.objects.create(
                    transfer_id=f'STOCKTAKE_{branch}_{product_id}_{int(time.time() * 1000)}',
                    branch=branch,
                    product_id=product_id,
                    product_name=product_name,
                    quantity=quantity,
                    target_quantity=quantity,
                    created_by=request.user.get_username(),
                    reference=reference,
                )
            break
        except OperationalError as error:
            if 'locked' not in str(error).lower() or attempt == 2:
                return JsonResponse({'status': 'error', 'message': 'Stock database is busy. Please retry in a moment.'}, status=503)
            time.sleep(0.2 * (attempt + 1))

    return JsonResponse({'status': 'ok', 'product_id': product_id, 'branch': branch, 'quantity': str(quantity)})


@login_required(login_url='/login/')
@csrf_exempt
def stocktake_branch_products(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        pin = str(payload.get('pin', '')).strip()
        reference = stocktake_reference(payload)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)
    if not pin or not request.user.check_password(pin):
        return JsonResponse({'status': 'error', 'message': 'Enter the correct PIN for your signed-in account.'}, status=403)
    if not reference:
        return JsonResponse({'status': 'error', 'message': STOCKTAKE_REFERENCE_REQUIRED}, status=400)

    batch_id = uuid.uuid4().hex
    queued_transfers = []
    skipped_pending = 0
    negative_zeroed = 0
    with transaction.atomic():
        products = list(without_deleted_products(ProductCatalog.objects.select_for_update().filter(
            branch__iexact=branch,
            branch_confirmed=True,
        )).order_by('product_id'))
        product_ids = [product.product_id for product in products]
        # Adjustments the branch has not picked up yet are replaced by this one, so every
        # product is in the new adjustment with its current branch quantity.
        replaced = StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id__in=product_ids,
            target_quantity__isnull=False,
            status='pending',
            claimed_at__isnull=True,
        ).update(status='cancelled')
        # Only the ones the branch is applying right now are left alone.
        pending_product_ids = set(StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id__in=product_ids,
            target_quantity__isnull=False,
            status__in=['pending', 'processing'],
        ).values_list('product_id', flat=True))

        for product in products:
            if product.product_id in pending_product_ids:
                skipped_pending += 1
                continue
            quantity = product.available_quantity
            if quantity < 0:
                quantity = Decimal('0')
                negative_zeroed += 1
            queued_transfers.append(StockTransfer(
                transfer_id=f'STOCKTAKE_BULK_{batch_id}_{product.product_id}',
                branch=product.branch,
                product_id=product.product_id,
                product_name=product.product_name,
                quantity=quantity,
                target_quantity=quantity,
                created_by=request.user.get_username(),
                before_branch_quantity=product.available_quantity,
                before_movement_balance=product.pos_movement_balance,
                reference=reference,
            ))

        StockTransfer.objects.bulk_create(queued_transfers)

    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'batch_id': batch_id,
        'queued': len(queued_transfers),
        'skipped_pending': skipped_pending,
        'negative_zeroed': negative_zeroed,
        'replaced': replaced,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def submit_branch_stock_updates(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    updates = payload.get('updates') if isinstance(payload, dict) else None
    if not isinstance(updates, list) or not updates:
        return JsonResponse({'status': 'error', 'message': 'Add at least one stock update before submitting.'}, status=400)
    reference = stocktake_reference(payload)

    now = timezone.now()
    online_branches = {
        branch.casefold(): branch
        for branch in BranchHeartbeat.objects.filter(
            last_seen__gte=now - timedelta(seconds=BRANCH_ONLINE_SECONDS),
        ).values_list('branch', flat=True)
    }
    batch_id = uuid.uuid4().hex
    validated_updates = []
    seen_pairs = set()

    for item in updates:
        if not isinstance(item, dict):
            return JsonResponse({'status': 'error', 'message': 'Each stock update must be an object.'}, status=400)

        branch = str(item.get('branch', '')).strip()
        product_name = str(item.get('product_name', '')).strip()
        mode = str(item.get('mode', '')).strip()
        try:
            product_id = int(item.get('product_id'))
            quantity = Decimal(str(item.get('quantity')))
        except (TypeError, ValueError, InvalidOperation):
            return JsonResponse({'status': 'error', 'message': 'Each update needs a valid product ID and whole-number quantity.'}, status=400)

        if (
            not branch
            or branch.casefold() == 'main'
            or not product_name
            or product_id <= 0
            or product_id > 2_147_483_647
            or mode not in {'stocktake', 'add'}
            or not quantity.is_finite()
            or quantity < 0
            or quantity > Decimal('999999999999999999')
            or quantity != whole_quantity(quantity)
            or (mode == 'add' and quantity == 0)
        ):
            return JsonResponse({'status': 'error', 'message': 'Use a valid branch, product, mode, and whole-number quantity. Added stock must be greater than zero.'}, status=400)

        branch_key = branch.casefold()
        canonical_branch = online_branches.get(branch_key)
        if canonical_branch is None:
            return JsonResponse({'status': 'error', 'message': f'{branch} is offline or reconnecting. Refresh the matrix before submitting.'}, status=409)

        pair = (branch_key, product_id)
        if pair in seen_pairs:
            return JsonResponse({'status': 'error', 'message': 'A product can only have one stock update per branch in a batch.'}, status=400)
        seen_pairs.add(pair)
        validated_updates.append({
            'branch': canonical_branch,
            'product_id': product_id,
            'product_name': product_name,
            'mode': mode,
            'quantity': quantity,
        })

    if not reference and any(item['mode'] == 'stocktake' for item in validated_updates):
        return JsonResponse({'status': 'error', 'message': STOCKTAKE_REFERENCE_REQUIRED}, status=400)

    with transaction.atomic():
        transfers = []
        for index, item in enumerate(validated_updates):
            catalog = ProductCatalog.objects.select_for_update().filter(
                branch__iexact=item['branch'],
                product_id=item['product_id'],
                branch_confirmed=True,
            ).first()
            if catalog is None:
                return JsonResponse({'status': 'error', 'message': f'{item["product_name"]} is no longer available at {item["branch"]}.'}, status=409)
            if deleted_at_branch(item['branch']).filter(product_id=item['product_id']).exists():
                return JsonResponse({'status': 'error', 'message': f'{item["product_name"]} has a deletion request and cannot receive stock updates.'}, status=409)
            if StockTransfer.objects.filter(
                branch__iexact=item['branch'],
                product_id=item['product_id'],
                status__in=['pending', 'processing'],
            ).exists():
                return JsonResponse({'status': 'error', 'message': f'{item["product_name"]} already has a stock update waiting at {item["branch"]}.'}, status=409)

            is_stocktake = item['mode'] == 'stocktake'
            transfers.append(StockTransfer(
                transfer_id=f'MATRIX_{batch_id}_{index}',
                branch=catalog.branch,
                product_id=item['product_id'],
                product_name=catalog.product_name or item['product_name'],
                quantity=item['quantity'],
                target_quantity=item['quantity'] if is_stocktake else None,
                created_by=request.user.get_username(),
                reference=reference,
            ))

        StockTransfer.objects.bulk_create(transfers)

    return JsonResponse({
        'status': 'accepted',
        'batch_id': batch_id,
        'queued': len(transfers),
        'message': f'{len(transfers)} stock update{"s" if len(transfers) != 1 else ""} queued for branch sync.',
    }, status=202)


def web_movement_balance_before(branch, product_id, row, fallback_balance=None, fallback_since=None):
    """The website's movement balance for a product just before one of its movement rows.

    Starts from the latest adjustment row before it; without one, from ``fallback_balance`` at
    ``fallback_since`` (the branch balance saved when the adjustment was queued). None when
    neither is known."""
    earlier = StockMovement.objects.filter(branch__iexact=branch, product_id=product_id).filter(
        Q(created_at__lt=row.created_at) | Q(created_at=row.created_at, id__lt=row.id),
    )
    last_adjustment = earlier.filter(
        movement_type__in=['adjusted', 'stocktake', 'maintained'],
    ).order_by('-created_at', '-id').first()
    if last_adjustment:
        balance = Decimal(str(last_adjustment.quantity))
        after = earlier.filter(
            Q(created_at__gt=last_adjustment.created_at)
            | Q(created_at=last_adjustment.created_at, id__gt=last_adjustment.id),
        )
    elif fallback_balance is not None and fallback_since is not None:
        balance = Decimal(str(fallback_balance))
        after = earlier.filter(created_at__gte=fallback_since)
    else:
        return None
    for movement_type, quantity in after.filter(movement_type__in=['received', 'sold']).values_list('movement_type', 'quantity'):
        balance += Decimal(str(quantity)) if movement_type == 'received' else -Decimal(str(quantity))
    return balance


# Quantum changes a product's stock balance just before it writes the sale's movement line. A
# snapshot read in between records a correction, and the sale itself arrives on a later sync.
EARLY_CORRECTION_WINDOW = timedelta(minutes=10)


def early_stock_corrections(branch, product_ids, now):
    """Products whose newest movement is a recent automatic POS correction, by product ID."""
    newest = {}
    for movement in StockMovement.objects.filter(
        branch__iexact=branch,
        product_id__in=product_ids,
        created_at__gte=now - EARLY_CORRECTION_WINDOW,
    ).order_by('created_at', 'id'):
        newest[movement.product_id] = movement
    return {
        product_id: movement for product_id, movement in newest.items()
        if movement.movement_type == 'maintained' and movement.source == 'pos_stock_snapshot'
    }


def adjustment_corrections(batch_id):
    """For each product of a movement adjustment: what it set, the movement balance just before it,
    what it wrongly added back, what earlier corrections already took off, and what is left."""
    originals = list(StockTransfer.objects.filter(
        transfer_id__startswith=f'STOCKTAKE_BULK_{batch_id}_',
        target_quantity__isnull=False,
        status='completed',
        repair_of='',
    ).order_by('product_name', 'product_id'))
    if not originals:
        return '', []
    branch = originals[0].branch
    product_ids = [transfer.product_id for transfer in originals]
    started = min(transfer.created_at for transfer in originals)
    stocktake_rows = {}
    for row in StockMovement.objects.filter(
        branch__iexact=branch,
        product_id__in=product_ids,
        movement_type='stocktake',
        created_at__gte=started,
        source__endswith='(stock take)',
    ).order_by('created_at', 'id'):
        stocktake_rows.setdefault(row.product_id, []).append(row)
    already = {}
    for repair_of, amount in StockTransfer.objects.filter(
        repair_of__in=[transfer.transfer_id for transfer in originals],
        status__in=['pending', 'processing', 'completed'],
        repair_amount__isnull=False,
    ).values_list('repair_of', 'repair_amount'):
        already[repair_of] = already.get(repair_of, Decimal('0')) + amount
    # Fixes run before corrections were worked out here did not record an amount: take what they
    # changed from the history (movement balance before their line minus what they set).
    for fix in StockTransfer.objects.filter(
        repair_of__in=[transfer.transfer_id for transfer in originals],
        status='completed',
        repair_amount__isnull=True,
    ):
        fix_row = StockMovement.objects.filter(
            branch__iexact=branch,
            product_id=fix.product_id,
            movement_type='stocktake',
            source__endswith='(stock take)',
            created_at__gte=fix.created_at,
        ).order_by('created_at', 'id').first()
        if fix_row is None:
            continue
        fix_before = web_movement_balance_before(branch, fix.product_id, fix_row)
        if fix_before is not None:
            already[fix.repair_of] = already.get(fix.repair_of, Decimal('0')) + (fix_before - Decimal(str(fix_row.quantity)))
    rows = []
    for transfer in originals:
        row = next((
            item for item in stocktake_rows.get(transfer.product_id, [])
            if item.created_at >= transfer.created_at
            and (transfer.completed_at is None or item.created_at <= transfer.completed_at + timedelta(minutes=5))
        ), None)
        if row is None:
            continue
        if transfer.after_branch_quantity is not None and transfer.after_branch_quantity != transfer.target_quantity:
            continue  # applied with the live balance (POSViewer 1.49+): nothing was added back
        set_to = Decimal(str(row.quantity))
        before = web_movement_balance_before(
            branch, transfer.product_id, row,
            fallback_balance=transfer.before_branch_quantity, fallback_since=transfer.created_at,
        )
        if before is None:
            continue  # no movement history to work from
        added_back = set_to - before
        if set_to == 0 and before < 0:
            added_back = Decimal('0')  # a negative balance set to zero on purpose
        taken = already.get(transfer.transfer_id, Decimal('0'))
        rows.append({
            'transfer_id': transfer.transfer_id,
            'product_id': transfer.product_id,
            'product_name': transfer.product_name,
            'adjusted_at': row.created_at.isoformat(),
            'before': str(before),
            'set_to': str(set_to),
            'added_back': str(added_back),
            'already_corrected': str(taken),
            'to_apply': str(added_back - taken),
        })
    return branch, rows


@login_required(login_url='/login/')
@csrf_exempt
def stocktake_branch_batch_corrections(request, batch_id):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    try:
        batch_id = uuid.UUID(batch_id).hex
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Invalid adjustment.'}, status=400)
    branch, rows = adjustment_corrections(batch_id)
    needed = [row for row in rows if Decimal(row['to_apply']) != 0]
    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'checked': len(rows),
        'products': needed,
        'units': str(sum((Decimal(row['to_apply']) for row in needed), Decimal('0'))),
    })


def report_balance(value):
    return str(value) if value is not None else None


@login_required(login_url='/login/')
@csrf_exempt
def stocktake_branch_reports(request):
    """The movement adjustments done for a branch, newest first, for the report's date list."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    branch = str(request.GET.get('branch', '')).strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)
    prefix = 'STOCKTAKE_BULK_'
    rows = StockTransfer.objects.filter(
        branch__iexact=branch,
        transfer_id__startswith=prefix,
        target_quantity__isnull=False,
    ).annotate(
        batch=Substr('transfer_id', len(prefix) + 1, 32),
    ).values('batch').annotate(
        started=Min('created_at'),
        finished=Max('completed_at'),
        total=Count('transfer_id'),
        completed=Count('transfer_id', filter=Q(status='completed')),
        failed=Count('transfer_id', filter=Q(status='failed')),
        pending=Count('transfer_id', filter=Q(status='pending', claimed_at__isnull=True)),
        in_progress=Count('transfer_id', filter=Q(status='processing') | Q(status='pending', claimed_at__isnull=False)),
        created_by=Max('created_by'),
        reference=Max('reference'),
    ).order_by('-started')
    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'batches': [{
            'batch_id': row['batch'],
            'started': row['started'].isoformat() if row['started'] else None,
            'finished': row['finished'].isoformat() if row['finished'] else None,
            'total': row['total'],
            'completed': row['completed'],
            'failed': row['failed'],
            'pending': row['pending'],
            'in_progress': row['in_progress'],
            'created_by': row['created_by'] or '',
            'reference': row['reference'] or '',
        } for row in rows[:200]],
    })


@login_required(login_url='/login/')
@csrf_exempt
def repair_stocktake_branch_batch(request, batch_id):
    """Take back off the sales an earlier adjustment undid.

    Adjustments queued before POSViewer 1.49 set each product to the branch balance saved when
    the button was pressed, so anything sold while it waited was added back. For each product of
    that adjustment the branch now adds up, in Quantum, the sales minus receipts between the
    button press and the adjustment line, and takes them off its current stock.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        batch_id = uuid.UUID(batch_id).hex
        payload = json.loads(request.body or '{}')
    except (ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid request.'}, status=400)
    pin = str(payload.get('pin', '')).strip()
    if not pin or not request.user.check_password(pin):
        return JsonResponse({'status': 'error', 'message': 'Enter the correct PIN for your signed-in account.'}, status=403)

    branch, corrections = adjustment_corrections(batch_id)
    corrections = {row['transfer_id']: row for row in corrections if Decimal(row['to_apply']) != 0}
    if not corrections:
        return JsonResponse({'status': 'error', 'message': 'Nothing to correct for this adjustment.'}, status=400)
    originals = list(StockTransfer.objects.filter(transfer_id__in=list(corrections)).order_by('product_id'))
    new_batch_id = uuid.uuid4().hex
    queued = []
    skipped_pending = 0
    with transaction.atomic():
        catalog = {
            product.product_id: product
            for product in ProductCatalog.objects.filter(
                branch__iexact=branch,
                product_id__in=[transfer.product_id for transfer in originals],
            )
        }
        busy = set(StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id__in=[transfer.product_id for transfer in originals],
            target_quantity__isnull=False,
            status__in=['pending', 'processing'],
        ).values_list('product_id', flat=True))
        for original in originals:
            if original.product_id in busy:
                skipped_pending += 1
                continue
            product = catalog.get(original.product_id)
            current = product.available_quantity if product else Decimal('0')
            queued.append(StockTransfer(
                transfer_id=f'STOCKTAKE_BULK_{new_batch_id}_{original.product_id}',
                branch=original.branch,
                product_id=original.product_id,
                product_name=original.product_name,
                quantity=max(current, Decimal('0')),
                target_quantity=max(current, Decimal('0')),
                created_by=request.user.get_username(),
                before_branch_quantity=current,
                before_movement_balance=product.pos_movement_balance if product else None,
                repair_of=original.transfer_id,
                repair_amount=Decimal(corrections[original.transfer_id]['to_apply']),
                reference=f'Correction: {original.reference}'[:255] if original.reference else 'Correction of earlier adjustment',
            ))
        StockTransfer.objects.bulk_create(queued)
    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'batch_id': new_batch_id,
        'queued': len(queued),
        'skipped_pending': skipped_pending,
        'negative_zeroed': 0,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def stocktake_branch_product(request):
    """Set one product at a branch to a counted quantity (stock and movement in Quantum)."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        quantity = Decimal(str(payload.get('quantity')))
        pin = str(payload.get('pin', '')).strip()
        reference = stocktake_reference(payload)
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch, product and a counted quantity are required.'}, status=400)
    if not branch or quantity < 0 or quantity != quantity.to_integral_value():
        return JsonResponse({'status': 'error', 'message': 'Enter a whole quantity of 0 or more.'}, status=400)
    if not pin or not request.user.check_password(pin):
        return JsonResponse({'status': 'error', 'message': 'Enter the correct PIN for your signed-in account.'}, status=403)
    if not reference:
        return JsonResponse({'status': 'error', 'message': STOCKTAKE_REFERENCE_REQUIRED}, status=400)
    product = ProductCatalog.objects.filter(branch__iexact=branch, product_id=product_id).first()
    if product is None:
        return JsonResponse({'status': 'error', 'message': 'That product is not at this branch.'}, status=404)
    with transaction.atomic():
        busy = StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id=product_id,
            target_quantity__isnull=False,
            status='processing',
        ).exists() or StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id=product_id,
            target_quantity__isnull=False,
            status='pending',
            claimed_at__isnull=False,
        ).exists()
        if busy:
            return JsonResponse({'status': 'error', 'message': 'The branch is applying an adjustment for this product right now. Try again in a minute.'}, status=409)
        # This count replaces any adjustment for the product the branch has not picked up yet.
        StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id=product_id,
            target_quantity__isnull=False,
            status='pending',
            claimed_at__isnull=True,
        ).update(status='cancelled')
        transfer = StockTransfer.objects.create(
            transfer_id=f'STOCKTAKE_ONE_{uuid.uuid4().hex}_{product_id}',
            branch=product.branch,
            product_id=product_id,
            product_name=product.product_name,
            quantity=quantity,
            target_quantity=quantity,
            created_by=request.user.get_username(),
            before_branch_quantity=product.available_quantity,
            before_movement_balance=product.pos_movement_balance,
            reference=reference,
        )
    return JsonResponse({'status': 'ok', 'transfer_id': transfer.transfer_id, 'quantity': str(quantity)})


@login_required(login_url='/login/')
@csrf_exempt
def stocktake_branch_batch(request, batch_id):
    if request.method not in {'GET', 'POST'}:
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)
    try:
        batch_id = uuid.UUID(batch_id).hex
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Invalid stocktake batch.'}, status=400)

    batch_prefix = f'STOCKTAKE_BULK_{batch_id}_'
    batch_transfers = StockTransfer.objects.filter(
        transfer_id__startswith=batch_prefix,
        target_quantity__isnull=False,
    )
    cancelled_now = 0
    if request.method == 'POST':
        try:
            payload = json.loads(request.body or '{}')
            transfer_id = str(payload.get('transfer_id', '')).strip()
        except json.JSONDecodeError:
            return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
        if transfer_id and not transfer_id.startswith(batch_prefix):
            return JsonResponse({'status': 'error', 'message': 'Product does not belong to this stocktake batch.'}, status=400)
        cancel_query = batch_transfers
        if transfer_id:
            cancel_query = cancel_query.filter(transfer_id=transfer_id)
            if not cancel_query.exists():
                return JsonResponse({'status': 'error', 'message': 'Stocktake product not found.'}, status=404)
        cancelled_now = cancel_query.filter(
            status='pending',
            claimed_at__isnull=True,
        ).update(status='cancelled')

    transfers = list(batch_transfers.order_by('product_name', 'product_id'))
    counts = {
        'completed': 0,
        'in_progress': 0,
        'pending': 0,
        'failed': 0,
        'cancelled': 0,
    }
    products = []
    for transfer in transfers:
        if transfer.status == 'pending' and transfer.claimed_at:
            status = 'in_progress'
        elif transfer.status == 'processing':
            status = 'in_progress'
        elif transfer.status in counts:
            status = transfer.status
        else:
            status = 'failed'
        counts[status] += 1
        products.append({
            'transfer_id': transfer.transfer_id,
            'product_id': transfer.product_id,
            'product_name': transfer.product_name,
            'quantity': str(transfer.target_quantity),
            'status': status,
            'can_cancel': status == 'pending',
            'before_branch_quantity': report_balance(transfer.before_branch_quantity),
            'before_movement_balance': report_balance(transfer.before_movement_balance),
            'after_branch_quantity': report_balance(transfer.after_branch_quantity),
            'after_movement_balance': report_balance(transfer.after_movement_balance),
            'completed_at': transfer.completed_at.isoformat() if transfer.completed_at else None,
            'is_fix': bool(transfer.repair_of),
            'error': transfer.last_error if transfer.status != 'completed' else '',
            'retry_after': transfer.retry_after.isoformat() if transfer.retry_after and transfer.status == 'pending' else None,
        })

    started = min((transfer.created_at for transfer in transfers), default=None)
    return JsonResponse({
        'status': 'ok',
        'batch_id': batch_id,
        'branch': transfers[0].branch if transfers else '',
        'started': started.isoformat() if started else None,
        'created_by': transfers[0].created_by if transfers else '',
        'total': len(transfers),
        'counts': counts,
        'products': products,
        'cancelled_now': cancelled_now,
    })


def movement_history_balances(branch, products):
    """The balance the website's movement history ends on, by product ID: the latest adjustment
    plus everything received and minus everything sold after it. Products with no history are
    left out."""
    # Per-product calculation (one indexed lookup per product) instead of two
    # correlated subqueries for every movement row in the branch's history.
    adjustment_types = ['adjusted', 'stocktake', 'maintained']
    latest_adjustments = StockMovement.objects.filter(
        branch__iexact=branch,
        product_id=OuterRef('product_id'),
        movement_type__in=adjustment_types,
    ).order_by('-created_at', '-id')
    epoch = timezone.make_aware(datetime(1970, 1, 1))
    movement_delta_query = StockMovement.objects.filter(
        branch__iexact=branch,
        product_id=OuterRef('product_id'),
        movement_type__in=['received', 'sold'],
    ).filter(
        Q(created_at__gt=OuterRef('adj_at'))
        | Q(created_at=OuterRef('adj_at'), id__gt=OuterRef('adj_id')),
    ).order_by().values('product_id').annotate(
        total=Sum(Case(
            When(movement_type='received', then=Cast('quantity', IntegerField())),
            When(movement_type='sold', then=-Cast('quantity', IntegerField())),
            default=0,
            output_field=IntegerField(),
        )),
    ).values('total')
    latest_adjustment_by_product = {}
    movement_deltas = {}
    for row in ProductCatalog.objects.filter(
        pk__in=[product.pk for product in products],
    ).order_by().annotate(
        adj_at=Coalesce(Subquery(latest_adjustments.values('created_at')[:1]), Value(epoch), output_field=DateTimeField()),
        adj_id=Coalesce(Subquery(latest_adjustments.values('id')[:1]), Value(0), output_field=BigIntegerField()),
        adj_quantity=Subquery(latest_adjustments.values('quantity')[:1]),
    ).annotate(
        delta=Subquery(movement_delta_query, output_field=IntegerField()),
    ).values_list('product_id', 'adj_quantity', 'delta'):
        product_id, adj_quantity, delta = row
        if adj_quantity is not None:
            latest_adjustment_by_product[product_id] = adj_quantity
        if delta is not None:
            movement_deltas[product_id] = delta
    return {
        product_id: latest_adjustment_by_product.get(product_id, 0) + movement_deltas.get(product_id, 0)
        for product_id in {*latest_adjustment_by_product, *movement_deltas}
    }


@csrf_exempt
@gzip_page
def stock_summary(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    branch = str(request.GET.get('branch', '')).strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)

    selected_date_value = str(request.GET.get('date', '')).strip()
    selected_date = parse_date(selected_date_value) if selected_date_value else timezone.localdate()
    if selected_date is None:
        return JsonResponse({'status': 'error', 'message': 'Use a valid date.'}, status=400)

    catalog = without_deleted_products(ProductCatalog.objects.filter(
        branch__iexact=branch,
        branch_confirmed=True,
    ))
    since = parse_datetime(str(request.GET.get('since', '')).strip())
    if since is not None and timezone.is_naive(since):
        since = timezone.make_aware(since, timezone.get_current_timezone())
    selected_day_start = timezone.make_aware(datetime.combine(selected_date, datetime.min.time()))
    selected_day_end = selected_day_start + timedelta(days=1)
    today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    snapshot_time = timezone.now()
    full_snapshot = since is None or timezone.localtime(since).date() != today_start.date()

    # Full snapshots are the expensive path and every open page + reload asks
    # for one. Share the result for a few seconds; clients then poll with
    # since=as_of, so nothing is missed.
    summary_cache_key = None
    if full_snapshot:
        summary_cache_key = 'lora:summary:' + hashlib.sha256(
            f'{branch.casefold()}:{selected_date.isoformat()}'.encode(),
        ).hexdigest()
        cached_summary = cache.get(summary_cache_key)
        if cached_summary is not None:
            return JsonResponse(cached_summary)

    if full_snapshot:
        products = list(catalog)
        removed_product_ids = []
    else:
        changed_since = since - timedelta(seconds=3)
        removed_product_ids = set(
            deleted_at_branch(branch).values_list('product_id', flat=True)
        )
        catalog_product_ids = catalog.values_list('product_id', flat=True)
        changed_product_ids = set(catalog.filter(
            updated_at__gte=changed_since,
        ).values_list('product_id', flat=True))
        changed_product_ids.update(MainStockBalance.objects.filter(
            product_id__in=catalog_product_ids,
            updated_at__gte=changed_since,
        ).values_list('product_id', flat=True))
        changed_product_ids.update(StockMovement.objects.filter(
            branch__iexact=branch,
            product_id__in=catalog_product_ids,
            created_at__gte=changed_since,
            created_at__lt=selected_day_end,
        ).values_list('product_id', flat=True))
        changed_product_ids.update(StockTransfer.objects.filter(
            branch__iexact=branch,
            product_id__in=catalog_product_ids,
        ).filter(
            Q(created_at__gte=changed_since)
            | Q(claimed_at__gte=changed_since)
            | Q(completed_at__gte=changed_since),
        ).values_list('product_id', flat=True))
        if not changed_product_ids:
            return JsonResponse({
                'status': 'ok',
                'branch': branch,
                'changed': bool(removed_product_ids),
                'full': False,
                'as_of': snapshot_time.isoformat(),
                'products': [],
                'removed_product_ids': sorted(removed_product_ids),
            })
        products = list(catalog.filter(product_id__in=changed_product_ids))

    product_ids = [product.product_id for product in products]
    balance_by_product = dict(MainStockBalance.objects.filter(
        product_id__in=product_ids,
    ).values_list('product_id', 'quantity'))

    movement_totals = StockMovement.objects.filter(
        branch__iexact=branch,
        product_id__in=product_ids,
        movement_type__in=['received', 'sold'],
        created_at__gte=selected_day_start,
        created_at__lt=selected_day_end,
    ).values('product_id', 'movement_type').annotate(total=Sum(Cast('quantity', IntegerField())))
    received_by_product = {}
    sold_by_product = {}
    for movement in movement_totals:
        if movement['movement_type'] == 'received':
            received_by_product[movement['product_id']] = movement['total'] or 0
        elif movement['movement_type'] == 'sold':
            sold_by_product[movement['product_id']] = movement['total'] or 0

    # Every kind of Lora movement each product had on the selected day.
    day_movement_types = {}
    for row in StockMovement.objects.filter(
        branch__iexact=branch,
        product_id__in=product_ids,
        created_at__gte=selected_day_start,
        created_at__lt=selected_day_end,
    ).order_by().values('product_id', 'movement_type').distinct():
        day_movement_types.setdefault(row['product_id'], set()).add(row['movement_type'])

    sent_by_product = {
        row['product_id']: row['total'] or 0
        for row in StockTransfer.objects.filter(
            product_id__in=product_ids,
            branch__iexact=branch,
            status__in=['pending', 'processing', 'completed'],
            created_at__gte=selected_day_start,
            created_at__lt=selected_day_end,
            # Stock takes set a balance; they are not stock sent to the branch.
            target_quantity__isnull=True,
        ).values('product_id').annotate(total=Sum(Cast('quantity', IntegerField())))
    }
    movement_balances = movement_history_balances(branch, products)
    summary = []
    for product in products:
        movement_balance = movement_balances.get(product.product_id, 0)
        if product.pos_movement_balance is not None:
            # The branch reports the balance its Quantum Product Movement screen shows.
            movement_balance = product.pos_movement_balance
        has_pos_daily_totals = product.pos_movement_date == selected_date
        summary.append({
            **product_payload(product),
            'main_quantity': str(balance_by_product.get(product.product_id, Decimal('0'))),
            'received_quantity': str(
                product.pos_received_quantity if has_pos_daily_totals and product.pos_received_quantity is not None
                else received_by_product.get(product.product_id, 0)
            ),
            'sent_quantity': str(sent_by_product.get(product.product_id, 0)),
            'sold_quantity': str(
                product.pos_sold_quantity if has_pos_daily_totals and product.pos_sold_quantity is not None
                else sold_by_product.get(product.product_id, 0)
            ),
            'available_quantity': str(product.available_quantity),
            'movement_balance': str(movement_balance),
            'day_movements': sorted(day_movement_types.get(product.product_id, ())),
        })
    response_data = {
        'status': 'ok',
        'branch': branch,
        'changed': True,
        'full': full_snapshot,
        'as_of': snapshot_time.isoformat(),
        'products': summary,
        'removed_product_ids': sorted(removed_product_ids),
    }
    if summary_cache_key:
        cache.set(summary_cache_key, response_data, 20)
    return JsonResponse(response_data)


@login_required(login_url='/login/')
def product_stock_matrix_data(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    catalog_rows = list(without_deleted_products(ProductCatalog.objects.all()).order_by('updated_at', 'pk').values(
        'branch',
        'product_id',
        'product_name',
        'available_quantity',
        'branch_confirmed',
    ))
    hidden = hidden_main_stock_branches()
    catalog_rows = [row for row in catalog_rows if row['branch'].strip().lower() not in hidden]
    branches = {}
    products = {}
    for row in catalog_rows:
        branch = row['branch'].strip()
        if branch and branch.casefold() != 'main':
            branch_key = branch.casefold()
            branches.setdefault(branch_key, {'key': branch_key, 'name': branch, 'online': False})

    now = timezone.now()
    for heartbeat in BranchHeartbeat.objects.only('branch', 'last_seen'):
        branch = heartbeat.branch.strip()
        if not branch or branch.casefold() == 'main' or branch.lower() in hidden:
            continue
        branch_key = branch.casefold()
        branch_data = branches.setdefault(
            branch_key,
            {'key': branch_key, 'name': branch, 'online': False},
        )
        branch_data['online'] = heartbeat.last_seen >= now - timedelta(seconds=BRANCH_ONLINE_SECONDS)

    online_branch_keys = {
        branch['key']
        for branch in branches.values()
        if branch['online']
    }

    for row in catalog_rows:
        product_id = row['product_id']
        branch = row['branch'].strip()
        branch_key = branch.casefold()
        if branch_key == 'main':
            product = products.setdefault(product_id, {
                'product_id': product_id,
                'product_name': row['product_name'],
                'quantities': {},
            })
            if row['product_name']:
                product['product_name'] = row['product_name']
        elif (
            branch_key in online_branch_keys
            and row['branch_confirmed']
        ):
            product = products.setdefault(product_id, {
                'product_id': product_id,
                'product_name': row['product_name'],
                'quantities': {},
            })
            product['quantities'][branch_key] = str(row['available_quantity'])

    products = {
        product_id: product
        for product_id, product in products.items()
        if product['quantities']
    }

    return JsonResponse({
        'branches': sorted(
            (branch for branch in branches.values() if branch['online']),
            key=lambda branch: branch['name'].casefold(),
        ),
        'products': sorted(
            products.values(),
            key=lambda product: (product['product_name'].casefold(), product['product_id']),
        ),
    })


@login_required(login_url='/login/')
def stock_movements(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    branch = str(request.GET.get('branch', '')).strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Select a branch first.'}, status=400)
    selected_date_value = request.GET.get('date', '').strip()
    selected_date = parse_date(selected_date_value) if selected_date_value else timezone.localdate()
    if selected_date is None:
        return JsonResponse({'status': 'error', 'message': 'Use a valid date.'}, status=400)
    timezone_offset_value = request.GET.get('timezone_offset', '0').strip()
    try:
        timezone_offset = int(timezone_offset_value)
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Use a valid timezone offset.'}, status=400)
    if not -840 <= timezone_offset <= 840:
        return JsonResponse({'status': 'error', 'message': 'Timezone offset is out of range.'}, status=400)
    local_day_start = datetime.combine(selected_date, datetime.min.time())
    day_start = timezone.make_aware(local_day_start + timedelta(minutes=timezone_offset))
    day_end = day_start + timedelta(days=1)
    movement_records = list(StockMovement.objects.filter(
        branch__iexact=branch,
        created_at__gte=day_start,
        created_at__lt=day_end,
    ).order_by('-created_at', '-id')[:2000])
    movement_events = []
    for movement in movement_records:
        if movement.source.casefold() == 'pos_stock_snapshot':
            continue
        movement_events.append((movement.created_at, movement.id, {
            'product_id': movement.product_id,
            'product_name': movement.product_name,
            'movement_type': (
                'maintained' if movement.movement_type == 'adjusted' and movement.source == 'pos_stock_snapshot'
                else 'stocktake' if movement.movement_type == 'adjusted' and '(stock take)' in movement.source.casefold()
                else movement.movement_type
            ),
            'quantity': str(movement.quantity),
            'source': {
                'branch_sync': 'POS sales',
                'pos_stock_snapshot': 'POS stock sync',
            }.get(movement.source, movement.source or 'System'),
            'reference': movement.reference,
            'created_at': movement.created_at.isoformat(),
        }))

    movements_by_product = {}
    for movement in movement_records:
        movements_by_product.setdefault(movement.product_id, []).append(movement)
    for product_movements in movements_by_product.values():
        product_movements.sort(key=lambda movement: (movement.created_at, movement.id))
        previous_snapshot = None
        expected_quantity = None
        for movement in product_movements:
            if movement.source.casefold() == 'pos_stock_snapshot':
                if previous_snapshot is not None:
                    quantity_delta = expected_quantity - movement.quantity
                    if quantity_delta != 0:
                        movement_events.append((movement.created_at, movement.id, {
                            'product_id': movement.product_id,
                            'product_name': movement.product_name,
                            'movement_type': 'sold' if quantity_delta > 0 else 'adjusted',
                            'quantity': str(abs(quantity_delta)),
                            'source': 'POS stock sync',
                            'created_at': movement.created_at.isoformat(),
                        }))
                previous_snapshot = movement
                expected_quantity = movement.quantity
            elif previous_snapshot is not None:
                if movement.movement_type in {'adjusted', 'stocktake', 'maintained'}:
                    expected_quantity = movement.quantity
                elif movement.movement_type == 'received':
                    expected_quantity += movement.quantity
                elif movement.movement_type == 'sold':
                    expected_quantity -= movement.quantity

    matched_movement_ids = set()
    transfers = StockTransfer.objects.filter(
        branch__iexact=branch,
        status='completed',
        target_quantity__isnull=True,
        created_at__gte=day_start,
        created_at__lt=day_end,
    ).order_by('-created_at')[:2000]
    for transfer in transfers:
        expected_source = transfer_movement_source(transfer)
        matching_movement = next((
            movement for movement in movement_records
            if movement.id not in matched_movement_ids
            and movement.product_id == transfer.product_id
            and movement.movement_type == 'received'
            and movement.quantity == transfer.quantity
            and movement.source == expected_source
            and abs((movement.created_at - transfer.created_at).total_seconds()) <= 10
        ), None)
        if matching_movement is not None:
            matched_movement_ids.add(matching_movement.id)
            continue

        movement_events.append((transfer.created_at, transfer.transfer_id, {
            'product_id': transfer.product_id,
            'product_name': transfer.product_name,
            'movement_type': 'received',
            'quantity': str(transfer.quantity),
            'source': 'Stock transfer',
            'created_at': transfer.created_at.isoformat(),
        }))

    movement_events.sort(key=lambda event: event[0], reverse=True)
    return JsonResponse({
        'status': 'ok',
        'movements': [event[2] for event in movement_events[:20]],
    })


def transfer_movement_source(transfer):
    """Movement source for a completed stock transfer: the user who sent it, then the branch."""
    return f'{transfer.created_by or "System"} (transfer to {transfer.branch})'


@login_required(login_url='/login/')
def product_movement_history_api(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    product_query = str(request.GET.get('product', '')).strip()
    product_id_value = str(request.GET.get('product_id', '')).strip()
    branch = str(request.GET.get('branch', '')).strip()
    from_date_value = request.GET.get('from', '').strip()
    to_date_value = request.GET.get('to', '').strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Select a branch first.'}, status=400)
    if not product_query and not product_id_value:
        return JsonResponse({'status': 'error', 'message': 'Select a product first.'}, status=400)
    try:
        product_id = int(product_id_value) if product_id_value else None
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Use a valid product ID.'}, status=400)
    if product_id is not None and product_id <= 0:
        return JsonResponse({'status': 'error', 'message': 'Use a valid product ID.'}, status=400)
    from_date = parse_date(from_date_value) if from_date_value else None
    to_date = parse_date(to_date_value) if to_date_value else None
    if (from_date_value and from_date is None) or (to_date_value and to_date is None):
        return JsonResponse({'status': 'error', 'message': 'Use valid dates.'}, status=400)
    if from_date and to_date and from_date > to_date:
        return JsonResponse({'status': 'error', 'message': 'The start date must be before the end date.'}, status=400)

    movements = StockMovement.objects.filter(branch__iexact=branch)
    if product_id is not None:
        movements = movements.filter(product_id=product_id)
    elif product_query:
        product_filters = Q(product_name__icontains=product_query)
        if product_query.isdigit():
            product_filters |= Q(product_id=int(product_query))
        movements = movements.filter(product_filters)

    # Dates on the page are the shop's local dates, not UTC: a sale at 00:30
    # Harare time belongs to that day, not the previous one.
    try:
        local_zone = ZoneInfo(getattr(settings, 'WHATSAPP_STOCK_TIME_ZONE', '') or 'Africa/Harare')
    except (ZoneInfoNotFoundError, ValueError):
        local_zone = ZoneInfo('UTC')

    all_movements = list(movements.order_by('created_at', 'id'))
    product_ids = {movement.product_id for movement in all_movements}
    running_balances = {product_id: Decimal('0') for product_id in product_ids}
    opening_balances = {}
    sold_total = Decimal('0')
    received_total = Decimal('0')
    sale_count = 0
    adjustment_count = 0
    sold_by_day = {}
    movement_rows = []
    for movement in all_movements:
        if movement.movement_type in {'adjusted', 'stocktake', 'maintained'}:
            running_balances[movement.product_id] = movement.quantity
        elif movement.movement_type == 'sold':
            running_balances[movement.product_id] -= movement.quantity
        else:
            running_balances[movement.product_id] += movement.quantity
        movement_day = movement.created_at.astimezone(local_zone).date()
        if from_date and movement_day < from_date:
            opening_balances[movement.product_id] = running_balances[movement.product_id]
            continue
        if to_date and movement_day > to_date:
            continue
        if movement.movement_type == 'sold':
            sold_total += movement.quantity
            sale_count += 1
            sold_by_day[movement_day] = sold_by_day.get(movement_day, Decimal('0')) + movement.quantity
        elif movement.movement_type == 'received':
            received_total += movement.quantity
        else:
            adjustment_count += 1
        movement_rows.append({
            'product_id': movement.product_id,
            'product_name': movement.product_name,
            'movement_type': movement.movement_type,
            'quantity': str(movement.quantity),
            'balance': str(running_balances[movement.product_id]),
            'branch': movement.branch or 'Main stock',
            'source': 'Sold' if movement.movement_type == 'sold' else (movement.source or 'System'),
            'reference': movement.reference,
            'created_at': movement.created_at.isoformat(),
        })
    # Closing balance = each product's balance after its last movement in the
    # range (or its opening balance if it had none); missing products open at 0.
    closing_by_product = dict(opening_balances)
    for row in movement_rows:
        closing_by_product[row['product_id']] = Decimal(row['balance'])
    closing_balance = sum(closing_by_product.values(), Decimal('0'))
    opening_balance = sum(opening_balances.values(), Decimal('0'))
    product_names = sorted({movement.product_name for movement in all_movements if movement.product_name})

    movement_rows.reverse()
    total_movements = len(movement_rows)
    movement_rows = movement_rows[:1000]
    return JsonResponse({
        'status': 'ok',
        'movements': movement_rows,
        'summary': {
            'from': from_date.isoformat() if from_date else None,
            'to': to_date.isoformat() if to_date else None,
            'product_count': len(product_ids),
            'product_names': product_names[:5],
            'sold_quantity': str(sold_total),
            'sale_count': sale_count,
            'received_quantity': str(received_total),
            'adjustment_count': adjustment_count,
            'opening_balance': str(opening_balance),
            'closing_balance': str(closing_balance),
            'movement_count': total_movements,
            'sold_by_day': [
                {'date': day.isoformat(), 'quantity': str(quantity)}
                for day, quantity in sorted(sold_by_day.items())
            ],
        },
    })


@login_required(login_url='/login/')
def stock_transfer_logs(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    date_value = request.GET.get('date', '').strip()
    branch = request.GET.get('branch', '').strip()
    product_query = request.GET.get('product', '').strip()
    product_id_value = request.GET.get('product_id', '').strip()
    start_value = request.GET.get('start_datetime', '').strip()
    end_value = request.GET.get('end_datetime', '').strip()
    try:
        limit = int(request.GET.get('limit', '200'))
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Use a valid transfer limit.'}, status=400)
    if not 1 <= limit <= 5000:
        return JsonResponse({'status': 'error', 'message': 'Transfer limit must be between 1 and 5000.'}, status=400)
    transfers = exclude_hidden_branches(StockTransfer.objects.order_by('-created_at'))
    selected_date = None
    if bool(start_value) != bool(end_value):
        return JsonResponse({'status': 'error', 'message': 'Provide both start and end date/time.'}, status=400)
    if start_value and end_value:
        start_datetime = parse_datetime(start_value)
        end_datetime = parse_datetime(end_value)
        if start_datetime is None or end_datetime is None:
            return JsonResponse({'status': 'error', 'message': 'Use valid start and end date/time values.'}, status=400)
        if timezone.is_naive(start_datetime):
            start_datetime = timezone.make_aware(start_datetime, timezone.get_current_timezone())
        if timezone.is_naive(end_datetime):
            end_datetime = timezone.make_aware(end_datetime, timezone.get_current_timezone())
        if start_datetime > end_datetime:
            return JsonResponse({'status': 'error', 'message': 'The start date/time must be before the end date/time.'}, status=400)
        transfers = transfers.filter(created_at__gte=start_datetime, created_at__lte=end_datetime)
    elif date_value:
        selected_date = parse_date(date_value)
        if selected_date is None:
            return JsonResponse({'status': 'error', 'message': 'Use a valid transfer date.'}, status=400)
        day_start = timezone.make_aware(datetime.combine(selected_date, datetime.min.time()))
        day_end = day_start + timedelta(days=1)
        transfers = transfers.filter(created_at__gte=day_start, created_at__lt=day_end)
    if branch:
        transfers = transfers.filter(branch__iexact=branch)
    if product_id_value:
        try:
            product_id = int(product_id_value)
        except ValueError:
            return JsonResponse({'status': 'error', 'message': 'Use a valid product ID.'}, status=400)
        if product_id <= 0:
            return JsonResponse({'status': 'error', 'message': 'Use a valid product ID.'}, status=400)
        transfers = transfers.filter(product_id=product_id)
    elif product_query:
        product_filter = Q(product_name__icontains=product_query)
        if product_query.isdigit():
            product_filter |= Q(product_id=int(product_query))
        transfers = transfers.filter(product_filter)

    transfer_rows = list(transfers[:limit + 1])
    truncated = len(transfer_rows) > limit
    transfer_rows = transfer_rows[:limit]
    return JsonResponse({
        'status': 'ok',
        'date': selected_date.isoformat() if selected_date else None,
        'truncated': truncated,
        'transfers': [
            {
                'transfer_id': transfer.transfer_id,
                'branch': transfer.branch,
                'product_id': transfer.product_id,
                'product_name': transfer.product_name,
                'quantity': str(transfer.quantity),
                'target_quantity': str(transfer.target_quantity) if transfer.target_quantity is not None else None,
                'status': transfer.status,
                'created_by': transfer.created_by or 'System',
                'reference': transfer.reference,
                'created_at': transfer.created_at.isoformat(),
                'completed_at': transfer.completed_at.isoformat() if transfer.completed_at else None,
            }
            for transfer in transfer_rows
        ],
    })


@csrf_exempt
def whatsapp_stock_lookup(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    configured_token = settings.WHATSAPP_STOCK_API_TOKEN
    supplied_token = request.headers.get('X-WhatsApp-Token', '')
    if not configured_token or not hmac.compare_digest(supplied_token, configured_token):
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)

    action = request.GET.get('action', 'transfers').strip().lower()
    if action == 'branches':
        catalog_branches = ProductCatalog.objects.filter(branch_confirmed=True).exclude(branch='')
        transfer_branches = StockTransfer.objects.exclude(branch='')
        branches_by_key = {
            name.casefold(): name
            for name in WHATSAPP_STOCK_BRANCHES
        }
        for name in catalog_branches.values_list('branch', flat=True).distinct():
            if name and name.casefold() != 'main':
                branches_by_key.setdefault(name.casefold(), name)
        for name in transfer_branches.values_list('branch', flat=True).distinct():
            if name and name.casefold() != 'main':
                branches_by_key.setdefault(name.casefold(), name)
        return JsonResponse({
            'status': 'ok',
            'branches': sorted(branches_by_key.values(), key=str.casefold),
        })

    if action not in {'transfers', 'received'}:
        return JsonResponse({'status': 'error', 'message': 'Unknown action'}, status=400)

    branch = request.GET.get('branch', '').strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required'}, status=400)

    stock_timezone = ZoneInfo(settings.WHATSAPP_STOCK_TIME_ZONE)
    today = timezone.now().astimezone(stock_timezone).date()
    selected_date_text = request.GET.get('date', '').strip()
    selected_date = parse_date(selected_date_text) if selected_date_text else today
    if selected_date is None:
        return JsonResponse({'status': 'error', 'message': 'Use a valid date in YYYY-MM-DD format.'}, status=400)

    day_start = datetime.combine(selected_date, datetime.min.time(), tzinfo=stock_timezone)
    day_end = day_start + timedelta(days=1)
    if action == 'received':
        receipts = StockMovement.objects.filter(
            branch__iexact=branch,
            movement_type='received',
            created_at__gte=day_start,
            created_at__lt=day_end,
        ).order_by('created_at', 'product_name')
        receipts = list(receipts)

        # Every stock take done at the branch that day (e.g. to undo stock sent by mistake): the
        # balance just before, what it was set to, and the change. Unchanged products are left out.
        adjustments = []
        stock_take_rows = StockMovement.objects.filter(
            branch__iexact=branch,
            movement_type__in=['stocktake', 'adjusted'],
            created_at__gte=day_start,
            created_at__lt=day_end,
        ).exclude(source='pos_stock_snapshot').order_by('created_at', 'id')
        for row in stock_take_rows:
            before = web_movement_balance_before(row.branch, row.product_id, row)
            after = Decimal(str(row.quantity))
            if before is not None and before == after:
                continue
            adjustments.append({
                'product_id': row.product_id,
                'product_name': row.product_name,
                'from_quantity': str(before) if before is not None else None,
                'to_quantity': str(after),
                'change': str(after - before) if before is not None else None,
                'adjusted_by': row.source.removesuffix(' (stock take)').strip() or 'System',
                'reference': row.reference,
                'adjusted_at': row.created_at.astimezone(stock_timezone).isoformat(),
            })

        product_ids = {receipt.product_id for receipt in receipts} | {item['product_id'] for item in adjustments}
        balances = {
            str(product_id): str(quantity)
            for product_id, quantity in ProductCatalog.objects.filter(
                branch__iexact=branch,
                product_id__in=product_ids,
            ).values_list('product_id', 'available_quantity')
        }
        return JsonResponse({
            'status': 'ok',
            'branch': branch,
            'date': selected_date.isoformat(),
            'receipts': [
                {
                    'product_id': receipt.product_id,
                    'product_name': receipt.product_name,
                    'quantity': str(receipt.quantity),
                    'received_at': receipt.created_at.astimezone(stock_timezone).isoformat(),
                }
                for receipt in receipts
            ],
            'adjustments': adjustments,
            'current_balances': balances,
        })

    transfers = StockTransfer.objects.filter(
        branch__iexact=branch,
        created_at__gte=day_start,
        created_at__lt=day_end,
    ).exclude(transfer_id__startswith='STOCKTAKE_').order_by('created_at', 'product_name')
    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'date': selected_date.isoformat(),
        'transfers': [
            {
                'transfer_id': transfer.transfer_id,
                'product_id': transfer.product_id,
                'product_name': transfer.product_name,
                'quantity': str(transfer.quantity),
                'status': transfer.status,
                'sent_at': transfer.created_at.astimezone(stock_timezone).isoformat(),
            }
            for transfer in transfers
        ],
    })


@login_required(login_url='/login/')
def movement_adjustment_history_api(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    branch = request.GET.get('branch', '').strip()
    query_text = request.GET.get('q', '').strip()
    from_date_text = request.GET.get('from', '').strip()
    to_date_text = request.GET.get('to', '').strip()
    from_date = parse_date(from_date_text) if from_date_text else None
    to_date = parse_date(to_date_text) if to_date_text else None
    if (from_date_text and from_date is None) or (to_date_text and to_date is None):
        return JsonResponse({'status': 'error', 'message': 'Use valid dates.'}, status=400)
    if from_date and to_date and from_date > to_date:
        return JsonResponse({'status': 'error', 'message': 'The start date must be before the end date.'}, status=400)

    adjustments = StockTransfer.objects.filter(
        transfer_id__startswith='STOCKTAKE_',
        target_quantity__isnull=False,
    )
    adjustments = exclude_hidden_branches(adjustments)
    branches = list(adjustments.exclude(branch='').values_list('branch', flat=True).distinct().order_by('branch'))
    if branch:
        adjustments = adjustments.filter(branch__iexact=branch)
    if query_text:
        search_filter = (
            Q(product_name__icontains=query_text)
            | Q(branch__icontains=query_text)
            | Q(created_by__icontains=query_text)
            | Q(reference__icontains=query_text)
            | Q(transfer_id__icontains=query_text)
        )
        if query_text.isdigit():
            search_filter |= Q(product_id=int(query_text))
        adjustments = adjustments.filter(search_filter)
    if from_date:
        start = timezone.make_aware(datetime.combine(from_date, datetime.min.time()))
        adjustments = adjustments.filter(created_at__gte=start)
    if to_date:
        end = timezone.make_aware(datetime.combine(to_date + timedelta(days=1), datetime.min.time()))
        adjustments = adjustments.filter(created_at__lt=end)

    total = adjustments.count()
    rows = list(adjustments.order_by('-created_at', '-transfer_id')[:1000])
    return JsonResponse({
        'status': 'ok',
        'count': len(rows),
        'total': total,
        'truncated': total > len(rows),
        'branches': branches,
        'adjustments': [
            {
                'transfer_id': transfer.transfer_id,
                'branch': transfer.branch,
                'product_id': transfer.product_id,
                'product_name': transfer.product_name,
                'quantity': str(transfer.target_quantity),
                'created_by': transfer.created_by or 'System',
                'reference': transfer.reference,
                'created_at': transfer.created_at.isoformat(),
                'completed_at': transfer.completed_at.isoformat() if transfer.completed_at else None,
                'status': 'in_progress' if transfer.status == 'processing' or (transfer.status == 'pending' and transfer.claimed_at) else transfer.status,
            }
            for transfer in rows
        ],
    })


@csrf_exempt
@gzip_page
def stock_movement_device_logs(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    # Honour ?since= so the Main PC only downloads new movements each minute
    # instead of the latest 2000 every time.
    server_time = timezone.now()
    since = parse_since_param(request)
    if since is None:
        movements = StockMovement.objects.order_by('-created_at', '-id')[:2000]
    else:
        movements = StockMovement.objects.filter(
            created_at__gte=since - timedelta(seconds=3),
        ).order_by('created_at', 'id')[:5000]
    return JsonResponse({
        'status': 'ok',
        'server_time': server_time.isoformat(),
        'movements': [
            {
                'id': movement.id,
                'branch': movement.branch,
                'product_id': movement.product_id,
                'product_name': movement.product_name,
                'movement_type': movement.movement_type,
                'quantity': str(movement.quantity),
                'source': movement.source or 'System',
                'created_at': movement.created_at.isoformat(),
            }
            for movement in movements
        ],
    })


@csrf_exempt
@gzip_page
def stock_transfer_device_logs(request):
    """Return transfer states for the Windows sync dashboard without claiming work."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    transfers = StockTransfer.objects.order_by('-created_at')[:200]
    return JsonResponse({
        'status': 'ok',
        'transfers': [
            {
                'id': transfer.transfer_id,
                'branch': transfer.branch,
                'product_id': transfer.product_id,
                'product_name': transfer.product_name,
                'quantity': str(transfer.quantity),
                'status': transfer.status,
                'created_at': transfer.created_at.isoformat(),
                'completed_at': transfer.completed_at.isoformat() if transfer.completed_at else None,
            }
            for transfer in transfers
        ],
    })


@csrf_exempt
@gzip_page
def cancellation_device_logs(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    server_time = timezone.now()
    since = parse_since_param(request)
    cancellations = DeletionRecord.objects.filter(
        status='processed',
        action='cancel_invoice',
    )
    if since is None:
        cancellations = cancellations.order_by('-confirmation_timestamp', '-timestamp')[:2000]
    else:
        window_start = since - timedelta(seconds=3)
        cancellations = cancellations.filter(
            Q(confirmation_timestamp__gte=window_start)
            | Q(confirmation_timestamp__isnull=True, timestamp__gte=window_start)
        ).order_by('confirmation_timestamp', 'timestamp')[:5000]
    return JsonResponse({
        'status': 'ok',
        'server_time': server_time.isoformat(),
        'cancellations': [
            {
                'id': record.deletion_id,
                'invoice': record.invoice,
                'branch': record.branch,
                'product_id': int(record.product_id) if str(record.product_id or '').isdigit() else None,
                'entry_no': record.entry_no,
                'deleted_rows': record.deleted_rows or 0,
                'status': record.status,
                'cancelled_at': (record.confirmation_timestamp or record.timestamp).isoformat(),
                'message': record.message,
            }
            for record in cancellations
        ],
    })


@csrf_exempt
def record_branch_sales(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        product_name = str(payload.get('product_name', '')).strip()
        quantity = Decimal(str(payload.get('quantity')))
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch, product ID, product name, and quantity are required.'}, status=400)
    if not branch or product_id <= 0 or not product_name or quantity <= 0 or quantity != whole_quantity(quantity):
        return JsonResponse({'status': 'error', 'message': 'Branch, product, and a positive whole-number quantity are required.'}, status=400)
    movement = StockMovement.objects.create(branch=branch, product_id=product_id, product_name=product_name, movement_type='sold', quantity=quantity, source='branch_sync')
    return JsonResponse({'status': 'ok', 'movement_id': movement.id})


@csrf_exempt
def publish_branch_stock_snapshot(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        products = payload.get('products', [])
        movement_date_value = payload.get('movement_date')
        movement_date = parse_date(str(movement_date_value)) if movement_date_value else timezone.localdate()
        if not isinstance(products, list):
            raise ValueError
        if movement_date is None:
            raise ValueError

        snapshots = []
        skipped_products = 0
        for item in products:
            # One bad POS row (blank name, non-numeric value) must not block the whole branch.
            # Fractional stock (e.g. weighed items) is rounded, as catalog quantities are whole numbers.
            try:
                if not isinstance(item, dict):
                    raise ValueError
                product_id = int(item.get('product_id'))
                product_name = str(item.get('product_name', '')).strip()
                quantity = whole_quantity(Decimal(str(item.get('available_quantity'))))
                sold_quantity = whole_quantity(abs(Decimal(str(item.get('sold_quantity', 0) or 0)))) if 'sold_quantity' in item else None
                received_quantity = whole_quantity(Decimal(str(item.get('received_quantity', 0) or 0))) if 'received_quantity' in item else None
                pos_movement_balance = None
                if item.get('movement_balance') not in (None, ''):
                    pos_movement_balance = Decimal(str(item.get('movement_balance'))).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
                selling_price = Decimal(str(item.get('selling_price', 0) or 0))
                if product_id <= 0 or not product_name or not selling_price.is_finite():
                    raise ValueError
                snapshot = {
                    'product_id': product_id,
                    'product_name': product_name,
                    'product_code': str(item.get('product_code', '')).strip(),
                    'barcode': str(item.get('barcode', '')).strip(),
                    'selling_price': selling_price,
                    'available_quantity': quantity,
                    'pos_movement_date': movement_date if sold_quantity is not None or received_quantity is not None else None,
                    'pos_sold_quantity': sold_quantity,
                    'pos_received_quantity': received_quantity,
                    'pos_movement_balance': pos_movement_balance,
                    'tax_rate': pos_tax_rate_from_snapshot(item),
                    'cost_price': pos_cost_price_from_snapshot(item),
                }
            except (TypeError, ValueError, InvalidOperation):
                skipped_products += 1
                continue
            snapshots.append(snapshot)
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch and valid product stock snapshots are required.'}, status=400)

    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)

    # Bulk version: a fixed handful of queries per batch instead of 1-4 queries
    # per product. Semantics match the old per-row get_or_create loop.
    updated = 0
    movements_recorded = 0
    now = timezone.now()
    snapshots = list({snapshot['product_id']: snapshot for snapshot in snapshots}.values())
    snapshot_ids = [snapshot['product_id'] for snapshot in snapshots]
    with transaction.atomic():
        deleted_product_ids = set(deleted_at_branch(branch).filter(
            product_id__in=snapshot_ids,
        ).values_list('product_id', flat=True))
        existing_products = {
            product.product_id: product
            for product in ProductCatalog.objects.select_for_update().filter(
                branch=branch,
                product_id__in=snapshot_ids,
            )
        }
        # Only products whose stock or counters moved need their history checked.
        moved_products = [
            existing_products[snapshot['product_id']]
            for snapshot in snapshots
            if snapshot['product_id'] in existing_products
            and snapshot['product_id'] not in deleted_product_ids
            and (
                existing_products[snapshot['product_id']].available_quantity != snapshot['available_quantity']
                or snapshot['pos_sold_quantity']
                or snapshot['pos_received_quantity']
            )
        ]
        history_balances = movement_history_balances(branch, moved_products) if moved_products else {}
        early_corrections = early_stock_corrections(
            branch, [product.product_id for product in moved_products], now,
        ) if moved_products else {}
        early_correction_ids = []
        products_to_create = []
        products_to_update = []
        update_field_names = set()
        movements_to_create = []
        sightings_to_save = []
        reported_names = {}
        for snapshot in snapshots:
            if snapshot['product_id'] in deleted_product_ids:
                # Deleted on the web but still active on this POS: remember where,
                # so the Deleted products page can show it.
                if branch.casefold() != 'main':
                    sightings_to_save.append(DeletedProductSighting(
                        branch=branch,
                        product_id=snapshot['product_id'],
                        product_name=snapshot['product_name'],
                        available_quantity=snapshot['available_quantity'],
                        last_seen=now,
                    ))
                continue

            reported_names[snapshot['product_id']] = snapshot['product_name']
            product = existing_products.get(snapshot['product_id'])
            created = product is None
            if created:
                product = ProductCatalog(
                    branch=branch,
                    product_id=snapshot['product_id'],
                    product_name=snapshot['product_name'],
                    product_code=snapshot['product_code'],
                    barcode=snapshot['barcode'],
                    selling_price=snapshot['selling_price'],
                    available_quantity=Decimal('0'),
                    branch_confirmed=True,
                    tax_rate=snapshot['tax_rate'] or Decimal('0'),
                    cost_price=snapshot['cost_price'],
                )
            previous_movement_date = product.pos_movement_date
            previous_sold_quantity = abs(product.pos_sold_quantity) if product.pos_sold_quantity is not None else Decimal('0')
            previous_received_quantity = product.pos_received_quantity if product.pos_received_quantity is not None else Decimal('0')
            previous_available_quantity = product.available_quantity
            quantity_changed = product.available_quantity != snapshot['available_quantity']
            sold_delta = Decimal('0')
            received_delta = Decimal('0')
            if snapshot['pos_sold_quantity'] is not None:
                sold_delta = max(snapshot['pos_sold_quantity'] - previous_sold_quantity, Decimal('0'))
                if previous_movement_date != snapshot['pos_movement_date'] or product.pos_sold_quantity is None:
                    sold_delta = snapshot['pos_sold_quantity']
            if snapshot['pos_received_quantity'] is not None:
                received_delta = max(snapshot['pos_received_quantity'] - previous_received_quantity, Decimal('0'))
                if previous_movement_date != snapshot['pos_movement_date'] or product.pos_received_quantity is None:
                    received_delta = snapshot['pos_received_quantity']
            # The history must end on the balance the POS reports, so compare with the history
            # itself, not only with the balance of the previous snapshot.
            history_balance = Decimal(history_balances.get(product.product_id, previous_available_quantity))
            counted_delta = received_delta - sold_delta
            needs_maintenance = False
            if quantity_changed or counted_delta or sold_delta:
                early_correction = early_corrections.get(product.product_id)
                if (
                    early_correction is not None
                    and (sold_delta or received_delta)
                    and history_balance + counted_delta != snapshot['available_quantity']
                ):
                    balance_before = web_movement_balance_before(branch, product.product_id, early_correction)
                    if balance_before is not None and (
                        early_correction.quantity == snapshot['available_quantity']
                        or balance_before + counted_delta == snapshot['available_quantity']
                    ):
                        # The correction was this sale (or receipt) seen early: the real line replaces it.
                        early_correction_ids.append(early_correction.id)
                        history_balance = balance_before
                needs_maintenance = history_balance + counted_delta != snapshot['available_quantity']
            changed_fields = []
            snapshot_fields = ('product_name', 'product_code', 'barcode', 'selling_price')
            if product.pending_product_name:
                # A name edited on the website wins until the POS reports it back.
                snapshot_fields = snapshot_fields[1:]
                if names_match(snapshot['product_name'], product.pending_product_name):
                    product.pending_product_name = ''
                    changed_fields.append('pending_product_name')
            for field in snapshot_fields:
                if getattr(product, field) != snapshot[field]:
                    setattr(product, field, snapshot[field])
                    changed_fields.append(field)
            for field in ('pos_movement_date', 'pos_sold_quantity', 'pos_received_quantity', 'pos_movement_balance'):
                if snapshot[field] is not None and getattr(product, field) != snapshot[field]:
                    setattr(product, field, snapshot[field])
                    changed_fields.append(field)
            # Fill in the POS tax rate only where the web has none yet, so a rate
            # set on the website is never overwritten by a branch sync.
            if (
                not created
                and snapshot['tax_rate']
                and not product.tax_rate
            ):
                product.tax_rate = snapshot['tax_rate']
                changed_fields.append('tax_rate')
            if snapshot['cost_price'] is not None:
                if product.pending_cost_price is not None:
                    # A cost set on the website wins until the POS reports it back.
                    if snapshot['cost_price'] == product.pending_cost_price:
                        product.pending_cost_price = None
                        product.previous_cost_price = None
                        changed_fields.extend(['pending_cost_price', 'previous_cost_price'])
                elif product.cost_price != snapshot['cost_price']:
                    product.cost_price = snapshot['cost_price']
                    changed_fields.append('cost_price')
            if quantity_changed:
                product.available_quantity = snapshot['available_quantity']
                changed_fields.append('available_quantity')
            if changed_fields or created:
                product.branch_confirmed = True
                product.updated_at = now
                if created:
                    products_to_create.append(product)
                else:
                    products_to_update.append(product)
                    update_field_names.update(changed_fields)
                updated += 1
            movement_rows = []
            if sold_delta > 0:
                movement_rows.append(('sold', sold_delta, 'POS sales'))
            if received_delta > 0:
                movement_rows.append(('received', received_delta, 'POS receiving'))
            if needs_maintenance:
                # Correct first, then sell and receive, so the running balance does not dip below
                # zero on the way (a half loaf is sold after its parent loaf is broken).
                balance_before_counted = snapshot['available_quantity'] - counted_delta
                if balance_before_counted >= 0:
                    movement_rows.insert(0, ('maintained', balance_before_counted, 'pos_stock_snapshot'))
                else:
                    movement_rows.append(('maintained', snapshot['available_quantity'], 'pos_stock_snapshot'))
            for movement_type, movement_quantity, movement_source in movement_rows:
                movements_to_create.append(StockMovement(
                    branch=branch,
                    product_id=product.product_id,
                    product_name=product.product_name,
                    movement_type=movement_type,
                    quantity=movement_quantity,
                    source=movement_source,
                ))

        if products_to_create:
            ProductCatalog.objects.bulk_create(products_to_create, batch_size=500)
        if products_to_update:
            ProductCatalog.objects.bulk_update(
                products_to_update,
                [*sorted(update_field_names), 'branch_confirmed', 'updated_at'],
                batch_size=500,
            )
        if early_correction_ids:
            StockMovement.objects.filter(id__in=early_correction_ids).delete()
        if movements_to_create:
            StockMovement.objects.bulk_create(movements_to_create, batch_size=500)
        movements_recorded = len(movements_to_create)
        # Any rename still waiting at this branch is done once its POS reports the new
        # name, even when the website had no row for the product here at rename time.
        if reported_names and branch.casefold() != 'main':
            confirm_branch_renames(branch, reported_names, now)
        if sightings_to_save:
            DeletedProductSighting.objects.bulk_create(
                sightings_to_save,
                update_conflicts=True,
                update_fields=['product_name', 'available_quantity', 'last_seen'],
                unique_fields=['branch', 'product_id'],
                batch_size=500,
            )
            auto_delete_still_active_products(
                DeletedProductSighting.objects.filter(
                    branch=branch,
                    product_id__in=[item.product_id for item in sightings_to_save],
                ),
                now=now,
            )

    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'updated': updated,
        'movements_recorded': movements_recorded,

        'skipped': skipped_products,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def create_stock_transfer(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        product_name = str(payload.get('product_name', '')).strip()
        quantity = Decimal(str(payload.get('quantity')))
    except (TypeError, ValueError, InvalidOperation):
        return JsonResponse({'status': 'error', 'message': 'Branch, product ID, and quantity are required.'}, status=400)

    if not branch or product_id <= 0 or not product_name or quantity <= 0 or quantity != whole_quantity(quantity):
        return JsonResponse({'status': 'error', 'message': 'Branch, product ID, and product name are required; quantity must be a positive whole number.'}, status=400)

    for attempt in range(3):
        try:
            with transaction.atomic():
                balance, _ = MainStockBalance.objects.select_for_update().get_or_create(product_id=product_id)
                balance.product_name = product_name
                balance.quantity += quantity
                balance.save(update_fields=['product_name', 'quantity', 'updated_at'])
                transfer = StockTransfer.objects.create(
                    transfer_id=f'TRANSFER_{branch}_{product_id}_{int(time.time() * 1000)}',
                    branch=branch,
                    product_id=product_id,
                    product_name=product_name,
                    quantity=quantity,
                    created_by=request.user.get_username(),
                )
            break
        except OperationalError as error:
            if 'locked' not in str(error).lower() or attempt == 2:
                return JsonResponse({'status': 'error', 'message': 'Stock database is busy. Please retry in a moment.'}, status=503)
            time.sleep(0.2 * (attempt + 1))

    return JsonResponse({'status': 'accepted', 'transfer': transfer_payload(transfer)}, status=202)


@login_required(login_url='/login/')
@csrf_exempt
def request_branch_price_update(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        product_name = str(payload.get('product_name', '')).strip()
        selling_price = Decimal(str(payload.get('selling_price')))
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch, product, and a valid price are required.'}, status=400)

    if not branch or product_id <= 0 or not product_name or selling_price < 0:
        return JsonResponse({'status': 'error', 'message': 'Branch, product, and a non-negative price are required.'}, status=400)

    try:
        catalog = ProductCatalog.objects.get(branch__iexact=branch, product_id=product_id)
    except ProductCatalog.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'The product was not found for the selected branch.'}, status=404)

    branch_catalogs = ProductCatalog.objects.filter(
        product_id=product_id,
        branch_confirmed=True,
    ).exclude(branch__iexact='MAIN')
    branches = list(branch_catalogs.order_by('branch').values_list('branch', flat=True))
    with transaction.atomic():
        branch_catalogs.update(
            product_name=product_name,
            pending_selling_price=selling_price,
            pending_price_update=True,
            updated_at=timezone.now(),
        )
        ProductCatalog.objects.update_or_create(
            branch='MAIN',
            product_id=product_id,
            defaults={
                'product_name': product_name,
                'product_code': catalog.product_code,
                'barcode': catalog.barcode,
                'selling_price': selling_price,
                'tax_rate': catalog.tax_rate,
                'branch_confirmed': True,
                'pending_selling_price': None,
                'pending_price_update': False,
                'pending_product_creation': False,
            },
        )
    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'accepted',
        'branch': catalog.branch,
        'branches': branches,
        'branch_count': len(branches),
        'product_id': catalog.product_id,
        'product_name': catalog.product_name,
        'selling_price': str(selling_price),
    }, status=202)


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def cancel_cost_price_updates(request):
    """Stop cost prices that branches have not applied yet; the website goes back to their old cost."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '') or '').strip()

    waiting = ProductCatalog.objects.filter(pending_cost_price__isnull=False)
    if branch:
        waiting = waiting.filter(branch__iexact=branch)
    with transaction.atomic():
        cancelled = waiting.update(
            cost_price=F('previous_cost_price'),
            pending_cost_price=None,
            previous_cost_price=None,
        )
    invalidate_product_catalog_cache()
    return JsonResponse({'status': 'ok', 'branch': branch, 'cancelled': cancelled})


@login_required(login_url='/login/')
@csrf_exempt
def cost_price_progress(request):
    """Per branch: how many web-saved cost prices its POS has not reported back yet."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    now = timezone.now()
    ignored = ignored_rename_branches() | hidden_main_stock_branches()
    last_seen = {item.branch.casefold(): item.last_seen for item in BranchHeartbeat.objects.only('branch', 'last_seen')}
    rows = (
        ProductCatalog.objects.filter(branch_confirmed=True)
        .exclude(branch__iexact='MAIN')
        .values('branch')
        .annotate(
            waiting=Count('pk', filter=Q(pending_cost_price__isnull=False)),
            # A cost that is set and not waiting was reported by the POS, so it runs Lora 1.44+.
            reported=Count('pk', filter=Q(cost_price__isnull=False, pending_cost_price__isnull=True)),
        )
    )
    branches = {}
    for row in rows:
        key = row['branch'].casefold()
        if key in ignored:
            continue
        entry = branches.setdefault(key, {'branch': row['branch'], 'waiting': 0, 'reported': 0})
        entry['waiting'] += row['waiting']
        entry['reported'] += row['reported']

    result = []
    for key, entry in branches.items():
        seen = last_seen.get(key)
        online = bool(seen and seen >= now - timedelta(seconds=BRANCH_ONLINE_SECONDS))
        if not entry['waiting']:
            state = 'done'
        elif not entry['reported']:
            state = 'needs_update'
        elif not online:
            state = 'offline'
        else:
            state = 'updating'
        result.append({
            'branch': entry['branch'],
            'waiting': entry['waiting'],
            'state': state,
            'online': online,
            'last_seen': seen.isoformat() if seen else None,
        })
    order = {'updating': 0, 'offline': 1, 'needs_update': 2, 'done': 3}
    result.sort(key=lambda item: (order[item['state']], item['branch'].casefold()))
    return JsonResponse({
        'status': 'ok',
        'server_time': now.isoformat(),
        'waiting': sum(item['waiting'] for item in result),
        'done': sum(1 for item in result if item['state'] == 'done'),
        'branches': result,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def copy_branch_cost_prices(request):
    """Use one branch's cost prices for every product at all the other branches."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    if not branch or branch.casefold() == 'main':
        return JsonResponse({'status': 'error', 'message': 'Select the branch whose cost prices should be used.'}, status=400)
    skip_zero = bool(payload.get('skip_zero'))

    source_rows = ProductCatalog.objects.filter(
        branch__iexact=branch,
        branch_confirmed=True,
        cost_price__isnull=False,
    )
    if skip_zero:
        # A zero cost is usually a cost that was never entered; keep the other branches' cost.
        source_rows = source_rows.exclude(cost_price=0)
    product_count = source_rows.values('product_id').distinct().count()
    if not product_count:
        message = (
            f'{branch} has no cost prices above zero to copy.' if skip_zero
            else f'{branch} has not reported any cost prices yet. It needs Lora 1.44 and one sync first.'
        )
        return JsonResponse({'status': 'error', 'message': message}, status=400)

    source_cost = Subquery(
        source_rows.filter(product_id=OuterRef('product_id')).order_by('-updated_at').values('cost_price')[:1]
    )
    now = timezone.now()
    with transaction.atomic():
        # Rows at the other branches (and MAIN) whose cost differs from the chosen branch's,
        # or is still waiting for a different cost to be applied.
        target_ids = list(
            ProductCatalog.objects.filter(
                Q(branch_confirmed=True) | Q(branch__iexact='MAIN'),
                product_id__in=source_rows.values('product_id'),
            ).exclude(
                branch__iexact=branch,
            ).annotate(
                source_cost=source_cost,
            ).exclude(
                Q(cost_price=F('source_cost')) & (Q(pending_cost_price__isnull=True) | Q(pending_cost_price=F('source_cost'))),
            ).values_list('pk', flat=True)
        )
        for index in range(0, len(target_ids), 500):
            ProductCatalog.objects.filter(pk__in=target_ids[index:index + 500]).update(
                previous_cost_price=Case(
                    When(pending_cost_price__isnull=True, then=F('cost_price')),
                    default=F('previous_cost_price'),
                ),
                cost_price=source_cost,
                pending_cost_price=source_cost,
                updated_at=now,
            )
        branch_count = ProductCatalog.objects.filter(
            pk__in=target_ids,
        ).exclude(branch__iexact='MAIN').values('branch').distinct().count() if target_ids else 0

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'ok',
        'branch': branch,
        'products': product_count,
        'skip_zero': skip_zero,
        'updated_rows': len(target_ids),
        'branch_count': branch_count,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def update_product_cost_price(request):
    """Save one cost price for a product at every branch; each POS applies it on sync."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        cost_price = Decimal(str(payload.get('cost_price')).strip()).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch, product, and a valid cost price are required.'}, status=400)

    if not branch or branch.casefold() == 'main' or product_id <= 0 or not cost_price.is_finite() or cost_price < 0 or cost_price >= Decimal('10000000000000000'):
        return JsonResponse({'status': 'error', 'message': 'Select a branch product and enter a cost price of 0 or more.'}, status=400)

    catalog = ProductCatalog.objects.filter(
        branch__iexact=branch,
        product_id=product_id,
        branch_confirmed=True,
    ).first()
    if catalog is None:
        return JsonResponse({'status': 'error', 'message': 'The product was not found for the selected branch.'}, status=404)

    now = timezone.now()
    with transaction.atomic():
        branch_count = ProductCatalog.objects.filter(
            product_id=product_id,
            branch_confirmed=True,
        ).exclude(branch__iexact='MAIN').update(
            previous_cost_price=Case(
                When(pending_cost_price__isnull=True, then=F('cost_price')),
                default=F('previous_cost_price'),
            ),
            cost_price=cost_price,
            pending_cost_price=cost_price,
            updated_at=now,
        )
        ProductCatalog.objects.filter(branch__iexact='MAIN', product_id=product_id).update(
            previous_cost_price=Case(
                When(pending_cost_price__isnull=True, then=F('cost_price')),
                default=F('previous_cost_price'),
            ),
            cost_price=cost_price,
            pending_cost_price=cost_price,
            updated_at=now,
        )

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'ok',
        'product_id': product_id,
        'product_name': catalog.product_name,
        'cost_price': str(cost_price),
        'branch_count': branch_count,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def update_product_tax_rate(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        tax_rate = Decimal(str(payload.get('tax_rate')))
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch, product, and a valid tax rate are required.'}, status=400)

    if not branch or branch.casefold() == 'main' or product_id <= 0 or tax_rate < 0 or tax_rate > 100:
        return JsonResponse({'status': 'error', 'message': 'Select a branch product and enter a tax rate from 0 to 100.'}, status=400)

    catalog = ProductCatalog.objects.filter(
        branch__iexact=branch,
        product_id=product_id,
        branch_confirmed=True,
    ).first()
    if catalog is None:
        return JsonResponse({'status': 'error', 'message': 'The product was not found for the selected branch.'}, status=404)

    with transaction.atomic():
        branch_count = ProductCatalog.objects.filter(
            product_id=product_id,
            branch_confirmed=True,
        ).exclude(branch__iexact='MAIN').update(tax_rate=tax_rate, updated_at=timezone.now())
        ProductCatalog.objects.filter(branch__iexact='MAIN', product_id=product_id).update(
            tax_rate=tax_rate,
            updated_at=timezone.now(),
        )

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'ok',
        'product_id': product_id,
        'product_name': catalog.product_name,
        'tax_rate': str(tax_rate),
        'branch_count': branch_count,
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def rename_product(request):
    """Rename a product everywhere; branches pick the new name up from the shared catalog."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        if not isinstance(payload, dict):
            raise ValueError
        product_id = int(payload.get('product_id') or 0)
        product_name = ' '.join(str(payload.get('product_name', '')).split())
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'A product and a new name are required.'}, status=400)

    max_length = ProductCatalog._meta.get_field('product_name').max_length
    if product_id <= 0 or not product_name:
        return JsonResponse({'status': 'error', 'message': 'Enter the new product name.'}, status=400)
    if len(product_name) > max_length:
        return JsonResponse({'status': 'error', 'message': f'Product names can be at most {max_length} characters.'}, status=400)

    deletions = ProductDeletionRequest.objects.filter(product_id=product_id).exclude(status='restored')
    if deletions.filter(branch_only=False).exists() or (
        # Deleted only at a branch with its own products: the others can still be renamed.
        deletions.exists()
        and not without_deleted_products(ProductCatalog.objects.filter(product_id=product_id)).exists()
    ):
        return JsonResponse({'status': 'error', 'message': 'This product is deleted. Restore it before renaming it.'}, status=409)

    with transaction.atomic():
        products = list(ProductCatalog.objects.select_for_update().filter(product_id=product_id))
        if not products:
            return JsonResponse({'status': 'error', 'message': 'The product was not found.'}, status=404)

        old_name = next(
            (item.product_name for item in products if item.branch.casefold() != 'main'),
            products[0].product_name,
        )
        now = timezone.now()
        for item in products:
            item.product_name = product_name
            # Every row keeps the website name until its POS reports it back. MAIN too:
            # the Main POS publishes its catalog with its own names and never pulls
            # renames, so without this its next publish would put the old name back
            # and the shared feed would hand that old name to the branches again.
            item.pending_product_name = product_name
            item.updated_at = now
        ProductCatalog.objects.bulk_update(products, ['product_name', 'pending_product_name', 'updated_at'])
        MainStockBalance.objects.filter(product_id=product_id).update(product_name=product_name)
        record_product_rename(product_id, old_name, product_name, request.user.get_username(), now)

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'ok',
        'product_id': product_id,
        'old_name': old_name,
        'product_name': product_name,
        'branch_count': sum(1 for item in products if item.branch.casefold() != 'main'),
    })


RENAME_BRANCH_ONLINE_WINDOW = timedelta(minutes=5)
RENAME_NOTIFICATION_WINDOW = timedelta(days=3)


def record_product_rename(product_id, old_name, new_name, renamed_by, now):
    """Save a website rename and the branches whose POS still has to apply it.

    Every branch that has the product is listed, plus every branch app that has
    ever connected, so a branch that is offline right now is shown as waiting.
    """
    branches = {}
    ignored = ignored_rename_branches()
    for branch in ProductCatalog.objects.filter(product_id=product_id).values_list('branch', flat=True):
        if branch and branch.casefold() != 'main' and branch.casefold() not in ignored:
            branches.setdefault(branch.casefold(), branch)
    for branch in BranchHeartbeat.objects.values_list('branch', flat=True):
        if branch and branch.casefold() != 'main' and branch.casefold() not in ignored:
            branches.setdefault(branch.casefold(), branch)
    rename = ProductRename.objects.create(
        product_id=product_id,
        old_name=old_name or '',
        new_name=new_name,
        renamed_by=renamed_by or '',
        renamed_at=now,
    )
    ProductRenameBranch.objects.bulk_create(
        [ProductRenameBranch(rename=rename, branch=branch) for branch in sorted(branches.values())],
        batch_size=500,
    )
    return rename


def ignored_rename_branches():
    """Branches left out of rename tracking, case-folded."""
    return {branch.casefold() for branch in RenameIgnoredBranch.objects.values_list('branch', flat=True)}


def confirm_branch_renames(branch, confirmed_names, now):
    """Mark renames as arrived at a branch whose POS reported the new name."""
    waiting = ProductRenameBranch.objects.filter(
        branch__iexact=branch,
        confirmed_at__isnull=True,
        rename__product_id__in=list(confirmed_names),
    ).select_related('rename')
    confirmed_ids = [
        item.id for item in waiting
        if names_match(item.rename.new_name, confirmed_names.get(item.rename.product_id))
    ]
    if confirmed_ids:
        ProductRenameBranch.objects.filter(id__in=confirmed_ids).update(confirmed_at=now)


def product_rename_rows(renames, now=None):
    now = now or timezone.now()
    last_seen = {item.branch.casefold(): item.last_seen for item in BranchHeartbeat.objects.only('branch', 'last_seen')}
    # Only the newest rename of a product is still being sent to branches.
    latest_ids = {}
    for row in ProductRename.objects.filter(
        product_id__in={rename.product_id for rename in renames},
    ).order_by('product_id', '-renamed_at', '-id').values('product_id', 'id'):
        latest_ids.setdefault(row['product_id'], row['id'])
    # The name the website has now; a branch row first, MAIN only as a fallback.
    current_names = {}
    for item in ProductCatalog.objects.filter(
        product_id__in={rename.product_id for rename in renames},
    ).order_by(
        Case(When(branch__iexact='MAIN', then=1), default=0, output_field=IntegerField()), '-updated_at',
    ).values('product_id', 'product_name', 'pending_product_name'):
        current_names.setdefault(item['product_id'], item['pending_product_name'] or item['product_name'])
    deleted_ids = set(ProductDeletionRequest.objects.filter(
        product_id__in={rename.product_id for rename in renames},
        branch_only=False,
    ).exclude(status='restored').values_list('product_id', flat=True))
    ignored = ignored_rename_branches() | hidden_main_stock_branches()
    rows = []
    for rename in renames:
        is_latest = latest_ids.get(rename.product_id) == rename.id
        branches = []
        for item in rename.branches.all():
            if item.branch.casefold() in ignored:
                continue  # removed from rename tracking; its rows are kept so it can be added back
            seen = last_seen.get(item.branch.casefold())
            if item.confirmed_at:
                state = 'updated'
            elif not is_latest:
                state = 'replaced'
            elif seen and now - seen <= RENAME_BRANCH_ONLINE_WINDOW:
                state = 'waiting'
            else:
                state = 'offline'
            branches.append({
                'branch': item.branch,
                'state': state,
                'confirmed_at': item.confirmed_at.isoformat() if item.confirmed_at else None,
                'forced_by': item.forced_by,
                'last_seen': seen.isoformat() if seen else None,
            })
        rows.append({
            'id': rename.id,
            'product_id': rename.product_id,
            'old_name': rename.old_name,
            'new_name': rename.new_name,
            'current_name': current_names.get(rename.product_id, rename.new_name),
            'deleted': rename.product_id in deleted_ids,
            'renamed_by': rename.renamed_by,
            'renamed_at': rename.renamed_at.isoformat(),
            'latest': is_latest,
            'updated_count': sum(1 for item in branches if item['state'] == 'updated'),
            'branch_count': len(branches),
            'branches': branches,
        })
    return rows


@login_required(login_url='/login/')
def product_rename_status(request):
    """Recent website renames and, per branch, whether its POS has the new name yet."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    renames = ProductRename.objects.prefetch_related('branches')
    product_id = str(request.GET.get('product_id', '')).strip()
    if product_id:
        try:
            renames = renames.filter(product_id=int(product_id))
        except ValueError:
            return JsonResponse({'status': 'error', 'message': 'Invalid product.'}, status=400)
    if str(request.GET.get('recent', '')).strip() == '1':
        # Notifications: renames of the last few days that are still the current name.
        try:
            days = min(max(int(request.GET.get('days') or RENAME_NOTIFICATION_WINDOW.days), 1), 14)
        except ValueError:
            days = RENAME_NOTIFICATION_WINDOW.days
        rows = product_rename_rows(list(renames.filter(
            renamed_at__gte=timezone.now() - timedelta(days=days),
        )[:50]))
        return JsonResponse({'status': 'ok', 'renames': [row for row in rows if row['latest']]})
    limit = 1000 if str(request.GET.get('all', '')).strip() == '1' else 100
    return JsonResponse({
        'status': 'ok',
        'renames': product_rename_rows(list(renames[:limit])),
        'removed_branches': removed_rename_branch_rows(),
    })


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def force_product_rename(request):
    """Send a rename again to the branches whose POS has not reported the new name yet.

    The name goes out again through the shared catalog on each branch's next sync. A
    branch only shows as updated once its own POS reports the new name back.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
        if not isinstance(payload, dict):
            raise ValueError
        rename_id = int(payload.get('rename_id') or 0)
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'A rename is required.'}, status=400)
    branch = ' '.join(str(payload.get('branch', '')).split())

    with transaction.atomic():
        rename = ProductRename.objects.select_for_update().filter(pk=rename_id).first()
        if rename is None:
            return JsonResponse({'status': 'error', 'message': 'The rename was not found.'}, status=404)
        latest = ProductRename.objects.filter(product_id=rename.product_id).order_by('-renamed_at', '-id').first()
        if latest.id != rename.id:
            return JsonResponse({'status': 'error', 'message': 'A newer rename has replaced this one.'}, status=409)
        ignored = ignored_rename_branches()
        waiting = [
            item for item in rename.branches.filter(confirmed_at__isnull=True)
            if item.branch.casefold() not in ignored
            and (not branch or item.branch.casefold() == branch.casefold())
        ]
        now = timezone.now()
        if waiting:
            ProductRenameBranch.objects.filter(id__in=[item.id for item in waiting]).update(
                forced_by=request.user.get_username(),
            )
            branch_filter = Q(branch__iexact='MAIN')
            for item in waiting:
                branch_filter |= Q(branch__iexact=item.branch)
            # The website name for those branches, and a fresh updated_at so the shared
            # catalog hands the name to them again on their next sync.
            ProductCatalog.objects.filter(branch_filter, product_id=rename.product_id).update(
                product_name=rename.new_name,
                pending_product_name=rename.new_name,
                updated_at=now,
            )
    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'ok',
        'rename_id': rename.id,
        'branches': [item.branch for item in waiting],
        'renames': product_rename_rows([ProductRename.objects.prefetch_related('branches').get(pk=rename.id)]),
    })


def removed_rename_branch_rows():
    return [
        {'branch': item.branch, 'removed_by': item.removed_by, 'removed_at': item.removed_at.isoformat()}
        for item in RenameIgnoredBranch.objects.all()
    ]


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def rename_tracking_branches(request):
    """Remove a branch from rename and deletion tracking (old or test branches), or add it back.

    Removed branches are left out of renames, rename popups and the deletion history, and
    new deletions are not sent to them. Their stock, history and POS sync are untouched.
    """
    if request.method == 'GET':
        return JsonResponse({'status': 'ok', 'removed_branches': removed_rename_branch_rows()})
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = ' '.join(str(payload.get('branch', '')).split())
    action = str(payload.get('action', '')).strip()
    if not branch or action not in ('remove', 'restore'):
        return JsonResponse({'status': 'error', 'message': 'A branch and an action (remove or restore) are required.'}, status=400)

    existing = RenameIgnoredBranch.objects.filter(branch__iexact=branch)
    if action == 'remove':
        if not existing.exists():
            RenameIgnoredBranch.objects.create(branch=branch, removed_by=request.user.get_username(), removed_at=timezone.now())
    else:
        existing.delete()
    return JsonResponse({'status': 'ok', 'branch': branch, 'action': action, 'removed_branches': removed_rename_branch_rows()})


FIRST_WEB_PRODUCT_ID = 12_100_000
MAX_PRODUCT_ID = 2_147_483_647


def product_id_taken(product_id):
    """An ID already used by a product, a queued product, or a deleted one (still in Quantum)."""
    return (
        ProductCatalog.objects.filter(product_id=product_id).exists()
        or ProductDeletionRequest.objects.filter(product_id=product_id).exists()
        or DeletedProductSighting.objects.filter(product_id=product_id).exists()
    )


def last_web_product_id():
    """The highest web Product ID known: the saved last one, or the highest in the catalog."""
    counter = ProductIdCounter.objects.filter(pk=1).values_list('last_product_id', flat=True).first()
    highest = ProductCatalog.objects.filter(product_id__gte=FIRST_WEB_PRODUCT_ID).aggregate(max_id=Max('product_id'))['max_id']
    known = [value for value in (counter, highest) if value is not None and value >= FIRST_WEB_PRODUCT_ID]
    return max(known) if known else None


def next_free_product_id(start):
    """The first ID from ``start`` upwards that nothing uses yet (None past the SQL limit)."""
    product_id = max(start, FIRST_WEB_PRODUCT_ID)
    while product_id <= MAX_PRODUCT_ID:
        if not product_id_taken(product_id):
            return product_id
        product_id += 1
    return None


@login_required(login_url='/login/')
def next_product_id(request):
    """The Product ID the Add product form should start from: the one after the last used."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    last_id = last_web_product_id()
    next_id = next_free_product_id((last_id or FIRST_WEB_PRODUCT_ID - 1) + 1)
    return JsonResponse({'status': 'ok', 'last_product_id': last_id, 'next_product_id': next_id})


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def create_branch_product(request):
    global BRANCH_HEARTBEAT_DB_AVAILABLE

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        requested_product_id = int(payload.get('product_id') or 0)
        product_name = str(payload.get('product_name', '')).strip()
        product_code = str(payload.get('product_code', '')).strip()
        barcode = str(payload.get('barcode', '')).strip()
        initial_quantity = Decimal('0')
        selling_price = Decimal(str(payload.get('selling_price', 0) or 0))
        tax_rate = Decimal(str(payload.get('tax_rate', 0) or 0))
        cost_value = str(payload.get('cost_price', '') or '').strip()
        cost_price = Decimal(cost_value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if cost_value else None
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch, product name, and a valid price are required.'}, status=400)

    if requested_product_id and requested_product_id < 12_100_000:
        return JsonResponse({'status': 'error', 'message': 'Product ID must be at least 12100000.'}, status=400)
    if requested_product_id > 2_147_483_647:
        return JsonResponse({'status': 'error', 'message': 'Product ID cannot exceed 2147483647.'}, status=400)
    if branch.casefold() == 'main' or not product_name or len(product_name) > 250:
        return JsonResponse({'status': 'error', 'message': 'A product name is required; Main cannot be selected as a branch.'}, status=400)
    if len(product_code) > 50 or len(barcode) > 100 or initial_quantity < 0 or initial_quantity != whole_quantity(initial_quantity) or selling_price < 0 or tax_rate < 0 or tax_rate > 100:
        return JsonResponse({'status': 'error', 'message': 'Product code, barcode, quantity, and price are invalid.'}, status=400)

    if cost_price is None or not cost_price.is_finite() or cost_price <= 0 or cost_price >= Decimal('10000000000000000'):
        return JsonResponse({'status': 'error', 'message': 'Enter a cost price greater than zero.'}, status=400)

    branch_targets = set(ProductCatalog.objects.exclude(branch__iexact='MAIN').exclude(branch='').values_list('branch', flat=True))
    if BRANCH_HEARTBEAT_DB_AVAILABLE:
        try:
            branch_targets.update(BranchHeartbeat.objects.values_list('branch', flat=True))
        except ProgrammingError:
            BRANCH_HEARTBEAT_DB_AVAILABLE = False
    if not BRANCH_HEARTBEAT_DB_AVAILABLE:
        branch_targets.update(item['name'] for item in CONNECTED_BRANCHES.values())
    if branch:
        branch_targets.add(branch)

    branches_by_key = {}
    for target in branch_targets:
        target = str(target).strip()
        if target and target.casefold() != 'main':
            branches_by_key.setdefault(target.casefold(), target)
    branches = sorted(branches_by_key.values(), key=str.casefold)
    if not branches:
        return JsonResponse({'status': 'error', 'message': 'No branches are registered to receive this product.'}, status=400)

    with transaction.atomic():
        # Locked so two people adding products at once cannot get the same ID.
        counter, _ = ProductIdCounter.objects.select_for_update().get_or_create(pk=1)
        if requested_product_id:
            start = requested_product_id
        else:
            start = (last_web_product_id() or FIRST_WEB_PRODUCT_ID - 1) + 1
        # A taken ID is not refused: the product gets the next free one instead.
        product_id = next_free_product_id(start)
        if product_id is None:
            return JsonResponse({'status': 'error', 'message': 'No free Product ID is left below 2147483647.'}, status=409)
        counter.last_product_id = max(counter.last_product_id, product_id)
        counter.updated_by = request.user.get_username()
        counter.save(update_fields=['last_product_id', 'updated_by', 'updated_at'])
        product_code = str(product_id + 1)
        products = ProductCatalog.objects.bulk_create([
            ProductCatalog(
                branch=target,
                product_id=product_id,
                product_name=product_name,
                product_code=product_code,
                barcode=barcode,
                pending_stock_quantity=initial_quantity,
                selling_price=selling_price,
                tax_rate=tax_rate,
                cost_price=cost_price,
                # Kept waiting until the branch POS reports this cost back, so branches whose
                # POSViewer creates products without a cost still get it from the catalog sync.
                pending_cost_price=cost_price,
                branch_confirmed=False,
                pending_product_creation=True,
            )
            for target in branches
        ])
        product = products[0]
    invalidate_product_catalog_cache()

    return JsonResponse({
        'status': 'accepted',
        'branch': product.branch,
        'product_id': product.product_id,
        'requested_product_id': requested_product_id or None,
        'skipped_taken_id': bool(requested_product_id) and product.product_id != requested_product_id,
        'product_name': product.product_name,
        'product_code': product.product_code,
        'barcode': product.barcode,
        'initial_quantity': str(product.pending_stock_quantity),
        'selling_price': str(product.selling_price),
        'cost_price': str(product.cost_price),
        'tax_rate': str(product.tax_rate),
        'branches': branches,
    }, status=202)


@csrf_exempt
@retry_on_database_lock
def complete_branch_product_creation(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
        actual_product_id = int(payload.get('actual_product_id') or product_id)
        success = bool(payload.get('success'))
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch and product are required.'}, status=400)

    try:
        product = ProductCatalog.objects.get(branch__iexact=branch, product_id=product_id)
    except ProductCatalog.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'The pending product was not found.'}, status=404)

    if success:
        with transaction.atomic():
            product.product_id = actual_product_id
            product.product_code = str(actual_product_id)
            product.branch_confirmed = True
            product.pending_product_creation = False
            product.save(update_fields=['product_id', 'product_code', 'branch_confirmed', 'pending_product_creation', 'updated_at'])
            ProductDeletionRequest.objects.filter(
                branch__iexact=product.branch,
                product_id=product_id,
                status='pending',
            ).update(
                product_id=actual_product_id,
                product_name=product.product_name,
                updated_at=timezone.now(),
            )
            # A branch with its own product numbering may use an ID that is another product in Main.
            own_numbering = (
                product.branch.strip().lower() in isolated_product_branches()
                and ProductCatalog.objects.filter(branch__iexact='MAIN', product_id=actual_product_id)
                .exclude(product_name__iexact=product.product_name).exists()
            )
            if not own_numbering:
                ProductCatalog.objects.update_or_create(
                    branch='MAIN',
                    product_id=actual_product_id,
                    defaults={
                        'product_name': product.product_name,
                        'product_code': product.product_code,
                        'barcode': product.barcode,
                        'selling_price': product.selling_price,
                        'tax_rate': product.tax_rate,
                        'cost_price': product.cost_price,
                        'branch_confirmed': True,
                        'pending_product_creation': False,
                    },
                )
                MainStockBalance.objects.get_or_create(
                    product_id=actual_product_id,
                    defaults={'product_name': product.product_name, 'quantity': 0},
                )
        invalidate_product_catalog_cache()
    return JsonResponse({'status': 'ok', 'branch': product.branch, 'product_id': product.product_id, 'success': success})


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def delete_branch_product(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id') or 0)
        password = str(payload.get('password', ''))
        # Preview: say which branches a deletion would reach, and queue nothing.
        preview = payload.get('preview') is True
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch and product are required.'}, status=400)

    if not preview and (not password or not request.user.check_password(password)):
        return JsonResponse({'status': 'error', 'message': 'Enter your account password to confirm product deletion.'}, status=403)
    if not branch or branch.casefold() == 'main' or product_id <= 0:
        return JsonResponse({'status': 'error', 'message': 'Select a branch product to delete.'}, status=400)

    with transaction.atomic():
        branch_products = list(ProductCatalog.objects.select_for_update().filter(
            product_id=product_id,
        ).exclude(branch__iexact='MAIN').order_by('branch'))
        product = next(
            (item for item in branch_products if item.branch.casefold() == branch.casefold()),
            None,
        )
        if product is None:
            return JsonResponse({'status': 'error', 'message': 'The product was not found for this branch.'}, status=404)
        if deleted_at_branch(product.branch).filter(product_id=product_id, status='pending').exists():
            return JsonResponse({'status': 'error', 'message': 'A deletion for this product is already queued.'}, status=409)

        isolated = isolated_product_branches()
        branch_only = product.branch.strip().lower() in isolated
        branch_targets = {item.branch for item in branch_products}
        if BRANCH_HEARTBEAT_DB_AVAILABLE:
            try:
                branch_targets.update(BranchHeartbeat.objects.values_list('branch', flat=True))
            except ProgrammingError:
                branch_targets.update(item['name'] for item in CONNECTED_BRANCHES.values())
        else:
            branch_targets.update(item['name'] for item in CONNECTED_BRANCHES.values())
        branch_targets.update(
            StockMovement.objects.exclude(branch='').values_list('branch', flat=True).distinct()
        )
        branch_targets.update(
            StockTransfer.objects.exclude(branch='').values_list('branch', flat=True).distinct()
        )
        branch_targets.update(
            DeletionRecord.objects.exclude(branch='').values_list('branch', flat=True).distinct()
        )
        branch_targets.update(
            SalesReportRequest.objects.exclude(branch='').values_list('branch', flat=True).distinct()
        )
        branch_targets.update(
            InvoiceReprintRequest.objects.exclude(branch='').values_list('branch', flat=True).distinct()
        )
        branches_by_key = {}
        ignored = ignored_rename_branches()
        for target in branch_targets:
            target = str(target).strip()
            if target and target.casefold() not in {'main', 'unknown'} and target.casefold() not in ignored:
                branches_by_key.setdefault(target.casefold(), target)
        products_by_branch = {item.branch.casefold(): item for item in branch_products}
        left_alone = []
        if branch_only:
            # This branch keeps its own products: nothing is deleted anywhere else.
            branches_by_key = {product.branch.casefold(): product.branch}
        else:
            # A branch that keeps its own products may use this number for another product.
            for key in [key for key in branches_by_key if key in isolated]:
                own = products_by_branch.get(key)
                if own is None or not names_match(own.product_name, product.product_name):
                    if own is not None:
                        left_alone.append({'branch': own.branch, 'product_name': own.product_name})
                    del branches_by_key[key]
        branches = sorted(branches_by_key.values(), key=str.casefold)
        if preview:
            return JsonResponse({
                'status': 'ok', 'branch_only': branch_only, 'branches': branches, 'left_alone': left_alone,
            })

        deletions = []
        for target_branch in branches:
            if StockTransfer.objects.filter(
                branch__iexact=target_branch,
                product_id=product_id,
                status__in=['pending', 'processing'],
            ).exists():
                return JsonResponse({
                    'status': 'error',
                    'message': f"Wait for this product's stock transfers to finish at {target_branch} before deleting it.",
                }, status=409)

            branch_product = products_by_branch.get(target_branch.casefold())
            deletions.append(ProductDeletionRequest(
                branch=target_branch,
                product_id=product_id,
                product_name=branch_product.product_name if branch_product else product.product_name,
                product_code=branch_product.product_code if branch_product else product.product_code,
                barcode=branch_product.barcode if branch_product else product.barcode,
                selling_price=branch_product.selling_price if branch_product else product.selling_price,
                tax_rate=branch_product.tax_rate if branch_product else product.tax_rate,
                requested_by=request.user.get_username(),
                branch_only=branch_only,
            ))
        if not any(item.branch.casefold() == product.branch.casefold() for item in deletions):
            deletions.append(ProductDeletionRequest(
                branch=product.branch,
                product_id=product_id,
                product_name=product.product_name,
                product_code=product.product_code,
                barcode=product.barcode,
                selling_price=product.selling_price,
                tax_rate=product.tax_rate,
                requested_by=request.user.get_username(),
                branch_only=branch_only,
            ))
        ProductDeletionRequest.objects.bulk_create(deletions)

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'accepted',
        'request_id': next(
            deletion.pk for deletion in deletions
            if deletion.branch.casefold() == product.branch.casefold()
        ),
        'branch': product.branch,
        'product_id': product.product_id,
        'product_name': product.product_name,
        'branches': [deletion.branch for deletion in deletions],
        'deletions': [
            {'request_id': deletion.pk, 'branch': deletion.branch}
            for deletion in deletions
        ],
    }, status=202)


@csrf_exempt
@retry_on_database_lock
def complete_branch_product_deletion(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        request_id = int(payload.get('request_id'))
        success = bool(payload.get('success'))
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch and deletion request are required.'}, status=400)

    if request_id < 0:
        return complete_branch_product_removal(branch, -request_id, success, payload)

    with transaction.atomic():
        deletion = ProductDeletionRequest.objects.select_for_update().filter(
            pk=request_id,
            branch__iexact=branch,
        ).first()
        if deletion is None:
            return JsonResponse({'status': 'error', 'message': 'The deletion request was not found.'}, status=404)
        if deletion.status != 'pending':
            return JsonResponse({'status': 'ok', 'deletion_status': deletion.status})

        deletion.status = 'completed' if success else 'failed'
        deletion.error = '' if success else str(payload.get('error', 'Product deletion failed.'))[:2000]
        deletion.save(update_fields=['status', 'error', 'updated_at'])
        if success:
            ProductCatalog.objects.filter(
                branch__iexact=deletion.branch,
                product_id=deletion.product_id,
            ).delete()
            DeletedProductSighting.objects.filter(
                branch__iexact=deletion.branch,
                product_id=deletion.product_id,
            ).delete()
            if deletion.branch_only and not ProductCatalog.objects.exclude(branch__iexact='MAIN').filter(
                product_id=deletion.product_id,
            ).exists():
                # It was this branch's own product: no other branch has it, so Main drops it too.
                ProductCatalog.objects.filter(
                    branch__iexact='MAIN',
                    product_id=deletion.product_id,
                    product_name__iexact=deletion.product_name,
                ).delete()

    invalidate_product_catalog_cache()
    return JsonResponse({'status': 'ok', 'request_id': deletion.pk, 'deletion_status': deletion.status})


def complete_branch_product_removal(branch, removal_id, success, payload):
    error = str(payload.get('error', '') or '')
    with transaction.atomic():
        removal = BranchProductRemoval.objects.select_for_update().filter(pk=removal_id, branch__iexact=branch).first()
        if removal is None:
            return JsonResponse({'status': 'error', 'message': 'The removal request was not found.'}, status=404)
        if removal.status != 'pending':
            return JsonResponse({'status': 'ok', 'removal_status': removal.status})
        # Already absent from the branch POS is as good as removed.
        if success or 'was not found' in error:
            removal.status = 'completed'
            removal.error = ''
            ProductCatalog.objects.filter(branch__iexact=removal.branch, product_id=removal.product_id).delete()
        else:
            removal.status = 'failed'
            removal.error = (error or 'Product removal failed.')[:2000]
        removal.save(update_fields=['status', 'error', 'updated_at'])
    invalidate_product_catalog_cache()
    return JsonResponse({'status': 'ok', 'request_id': -removal.pk, 'removal_status': removal.status})


@csrf_exempt
@retry_on_database_lock
def complete_branch_price_update(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch', '')).strip()
        product_id = int(payload.get('product_id'))
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch and product are required.'}, status=400)

    if not branch or product_id <= 0:
        return JsonResponse({'status': 'error', 'message': 'Branch and product are required.'}, status=400)

    try:
        catalog = ProductCatalog.objects.get(branch__iexact=branch, product_id=product_id)
    except ProductCatalog.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'The product was not found for the selected branch.'}, status=404)

    if payload.get('success'):
        if catalog.pending_price_update and catalog.pending_selling_price is not None:
            catalog.selling_price = catalog.pending_selling_price
            catalog.pending_selling_price = None
            catalog.pending_price_update = False
            catalog.save(update_fields=['selling_price', 'pending_selling_price', 'pending_price_update', 'updated_at'])

    return JsonResponse({'status': 'ok', 'product_id': product_id, 'branch': branch, 'success': bool(payload.get('success'))})


@login_required(login_url='/login/')
def product_catalog(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    query = str(request.GET.get('q', '')).strip()
    branch = str(request.GET.get('branch', '')).strip()
    cache_version = cache.get(PRODUCT_CACHE_VERSION_KEY, 0)
    request_key = hashlib.sha256(f'{branch.casefold()}:{query.casefold()}'.encode()).hexdigest()
    cache_key = f'lora:products:{cache_version}:{request_key}'
    cached_products = cache.get(cache_key)
    if cached_products is not None:
        return JsonResponse({'status': 'ok', 'products': cached_products})

    products = without_deleted_products(ProductCatalog.objects.filter(branch__iexact=branch or 'MAIN'))
    if branch and branch.casefold() != 'main':
        products = products.filter(branch_confirmed=True)
    if query:
        query_value = query.strip()
        product_filters = (
            Q(product_name__icontains=query_value)
            | Q(product_code__icontains=query_value)
            | Q(barcode__icontains=query_value)
        )
        try:
            product_id_filter = int(query_value)
        except ValueError:
            product_id_filter = None
        if product_id_filter is not None:
            product_filters |= Q(product_id=product_id_filter)
        products = products.filter(product_filters)[:30]
    else:
        products = products[:3000]
    product_rows = [product_payload(product) for product in products]
    cache.set(cache_key, product_rows, PRODUCT_CACHE_SECONDS)
    return JsonResponse({'status': 'ok', 'products': product_rows})


@login_required(login_url='/login/')
def deleted_products(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    auto_delete_still_active_products_throttled()

    # Old/test branches and branches hidden on the Settings page are left out.
    ignored = ignored_rename_branches() | hidden_main_stock_branches()
    deletions = [
        item for item in ProductDeletionRequest.objects.order_by('-updated_at', '-pk')
        if item.branch.casefold() not in ignored
    ]
    isolated = isolated_product_branches()
    # A branch-only deletion is listed by itself: the number can be another product elsewhere.
    deletions_by_product = {}
    for item in deletions:
        deletions_by_product.setdefault((item.product_id, deletion_scope(item)), []).append(item)
    deleted_product_ids = {product_id for product_id, _ in deletions_by_product}
    branch_products = {}
    for product in ProductCatalog.objects.filter(
        product_id__in=deleted_product_ids,
    ).exclude(branch__iexact='MAIN'):
        if product.branch.casefold() not in ignored:
            branch_products.setdefault(product.product_id, []).append(product)
    restore_status_by_product = {}
    for key, product_deletions in deletions_by_product.items():
        product_id, scope = key
        deleted_branches = {item.branch.strip().casefold() for item in product_deletions}
        branch_catalogs = [
            product for product in branch_products.get(product_id, [])
            if product.branch.strip().casefold() in deleted_branches
            or (not scope and product.branch.strip().lower() not in isolated)
        ]
        if any(product.pending_product_creation for product in branch_catalogs):
            restore_status_by_product[key] = 'queued'
        elif any(item.status == 'restored' for item in product_deletions) and branch_catalogs and all(
            product.branch_confirmed for product in branch_catalogs
        ):
            restore_status_by_product[key] = 'restored'
        elif any(item.status == 'restored' for item in product_deletions):
            restore_status_by_product[key] = 'waiting'
        else:
            restore_status_by_product[key] = 'not_restored'
    kept_off = {
        (branch.strip().casefold(), product_id)
        for branch, product_id in BranchProductRemoval.objects.filter(
            product_id__in=deleted_product_ids,
        ).values_list('branch', 'product_id')
    }
    products = []
    for item in deletions:
        products.append({
            'branch': item.branch,
            'kept_off': (item.branch.strip().casefold(), item.product_id) in kept_off,
            'product_id': item.product_id,
            'product_name': item.product_name,
            'scope': deletion_scope(item),
            'restore_status': restore_status_by_product[(item.product_id, deletion_scope(item))],
            'deleted_by': item.requested_by,
            'deleted_at': item.updated_at.isoformat(),
            'status': item.status,
        })
    return JsonResponse({
        'status': 'ok',
        'products': products,
        'still_active': deleted_products_still_active(),
    })


def deleted_products_still_active():
    """Deleted products that a branch POS still reports as active, grouped by product."""
    ignored = ignored_rename_branches()
    sightings = sightings_still_deleted(
        item for item in DeletedProductSighting.objects.all()
        if item.branch.casefold() not in ignored
    )
    pending = {
        (branch.casefold(), product_id)
        for branch, product_id in ProductDeletionRequest.objects.filter(
            product_id__in={item.product_id for item in sightings},
            status='pending',
        ).values_list('branch', 'product_id')
    }
    latest_at_branch = {}
    requests_at_branch = {}
    for item in ProductDeletionRequest.objects.filter(
        product_id__in={item.product_id for item in sightings},
    ).exclude(status='restored').order_by('-updated_at', '-pk'):
        key = (item.branch.casefold(), item.product_id)
        latest_at_branch.setdefault(key, item)
        requests_at_branch.setdefault(key, []).append(item)
    grouped = {}
    for sighting in sorted(sightings, key=lambda item: (item.product_name.casefold(), item.product_id, item.branch.casefold())):
        latest = latest_at_branch.get((sighting.branch.casefold(), sighting.product_id))
        scope = deletion_scope(latest) if latest else ''
        entry = grouped.setdefault((sighting.product_id, scope), {
            'product_id': sighting.product_id,
            'scope': scope,
            'product_name': sighting.product_name,
            'branches': [],
        })
        entry['branches'].append({
            'branch': sighting.branch,
            'available_quantity': str(sighting.available_quantity),
            'last_seen': sighting.last_seen.isoformat(),
            'deletion_pending': (sighting.branch.casefold(), sighting.product_id) in pending,
            'deletion_failed': getattr(latest_at_branch.get((sighting.branch.casefold(), sighting.product_id)), 'status', '') == 'failed',
            'error': getattr(latest_at_branch.get((sighting.branch.casefold(), sighting.product_id)), 'error', ''),
            'auto_sync': getattr(latest_at_branch.get((sighting.branch.casefold(), sighting.product_id)), 'requested_by', '') == AUTO_DELETE_USER,
            'auto_gave_up': auto_delete_attempts(requests_at_branch.get((sighting.branch.casefold(), sighting.product_id), [])) >= AUTO_DELETE_MAX_ATTEMPTS,
        })
    return list(grouped.values())


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def delete_product_at_remaining_branches(request):
    """Queue the deletion again at the branches that still have a deleted product active."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        if not isinstance(payload, dict):
            raise ValueError
        product_id = int(payload.get('product_id') or 0)
        password = str(payload.get('password', ''))
        scope = str(payload.get('scope') or '').strip().casefold()
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'A valid product ID is required.'}, status=400)

    if not password or not request.user.check_password(password):
        return JsonResponse({'status': 'error', 'message': 'Enter your account password to confirm product deletion.'}, status=403)
    if product_id <= 0:
        return JsonResponse({'status': 'error', 'message': 'A valid product ID is required.'}, status=400)

    with transaction.atomic():
        deletions = list(ProductDeletionRequest.objects.select_for_update().filter(
            product_id=product_id,
        ).exclude(status='restored').order_by('-updated_at', '-pk'))
        own_scopes = {deletion_scope(item) for item in deletions} - {''}
        deletions = [item for item in deletions if deletion_scope(item) == scope]
        if not deletions:
            return JsonResponse({'status': 'error', 'message': 'This product is not deleted.'}, status=409)
        ignored = ignored_rename_branches()
        sightings = sightings_still_deleted(
            item for item in DeletedProductSighting.objects.filter(product_id=product_id).order_by('branch')
            if item.branch.casefold() not in ignored
            and (item.branch.strip().casefold() == scope if scope else item.branch.strip().casefold() not in own_scopes)
        )
        if not sightings:
            return JsonResponse({'status': 'error', 'message': 'No branch still has this product active.'}, status=404)

        def first_known(field):
            # Newest deletion record that actually has this detail (older records may be blank).
            for item in deletions:
                value = getattr(item, field)
                if value not in ('', None) and value != 0:
                    return value
            return getattr(deletions[0], field)

        pending_branches = {item.branch.casefold() for item in deletions if item.status == 'pending'}
        queued = []
        for sighting in sightings:
            if sighting.branch.casefold() in pending_branches:
                continue
            ProductDeletionRequest.objects.create(
                branch=sighting.branch,
                product_id=product_id,
                product_name=sighting.product_name or first_known('product_name'),
                product_code=first_known('product_code'),
                barcode=first_known('barcode'),
                selling_price=first_known('selling_price'),
                tax_rate=first_known('tax_rate'),
                requested_by=request.user.get_username(),
                branch_only=bool(scope),
            )
            queued.append(sighting.branch)

    return JsonResponse({
        'status': 'accepted',
        'product_id': product_id,
        'branches': queued,
        'already_queued': [item.branch for item in sightings if item.branch not in queued],
    }, status=202)


def restore_product_at_branches(product_id, wanted, username):
    """Restore a deleted product at the chosen branches only.

    Product IDs are not unique across branches with their own numbering, so each
    branch gets back the name and price its own deletion recorded. Every other branch
    keeps it removed through BranchProductRemoval, which also stops the shared
    catalog from sending the product there again.
    """
    with transaction.atomic():
        deletions = list(
            ProductDeletionRequest.objects.select_for_update()
            .filter(product_id=product_id).order_by('-updated_at', '-pk')
        )
        if not deletions:
            return JsonResponse({'status': 'error', 'message': 'No deletion history was found for this product.'}, status=404)
        latest = {}
        for item in deletions:
            latest.setdefault(item.branch.strip().casefold(), item)
        wanted_keys = {name.casefold() for name in wanted}
        unknown = [name for name in wanted if name.casefold() not in latest]
        if unknown:
            return JsonResponse({'status': 'error', 'message': f"This product was not deleted at: {', '.join(unknown)}."}, status=400)
        # A branch-only deletion stands by itself: restoring another branch does not touch it,
        # and restoring it does not touch the product with this number elsewhere.
        only_own = all(latest[key].branch_only for key in wanted_keys)
        latest = {
            key: item for key, item in latest.items()
            if key in wanted_keys or (not only_own and not item.branch_only)
        }
        unnamed = [latest[key].branch for key in wanted_keys if not latest[key].product_name.strip()]
        if unnamed:
            return JsonResponse({'status': 'error', 'message': f"Product details are unavailable for: {', '.join(unnamed)}."}, status=409)

        still_on_pos = {
            branch.strip().casefold()
            for branch in DeletedProductSighting.objects.filter(product_id=product_id).values_list('branch', flat=True)
        }
        removals = {
            row.branch.strip().casefold(): row
            for row in BranchProductRemoval.objects.select_for_update().filter(product_id=product_id)
        }
        restored = sorted((latest[key].branch for key in wanted_keys), key=str.casefold)
        for key, deletion in latest.items():
            catalog = ProductCatalog.objects.select_for_update().filter(
                branch__iexact=deletion.branch, product_id=product_id,
            )
            removal = removals.get(key)
            if key in wanted_keys:
                if deletion.status == 'restored' and removal is None and catalog.filter(branch_confirmed=True).exists():
                    continue  # already back in use at this branch
                product = catalog.first() or ProductCatalog(branch=deletion.branch, product_id=product_id, available_quantity=0)
                product.product_name = deletion.product_name
                product.product_code = deletion.product_code
                product.barcode = deletion.barcode
                product.selling_price = deletion.selling_price
                product.tax_rate = deletion.tax_rate
                product.branch_confirmed = False
                product.pending_product_creation = True
                product.pending_stock_quantity = 0
                product.save()
                if removal is not None:
                    removal.delete()
                continue
            if deletion.status == 'restored':
                continue  # already back in use at this branch
            gone = key not in still_on_pos and (
                deletion.status == 'completed' or 'was not found' in deletion.error
            )
            if removal is None:
                removal = BranchProductRemoval(branch=deletion.branch, product_id=product_id)
            removal.product_name = deletion.product_name
            removal.source_branch = restored[0]
            removal.status = 'completed' if gone else 'pending'
            removal.error = ''
            removal.requested_by = username
            removal.save()
            catalog.delete()

        handled = Q()
        for item in latest.values():
            handled |= Q(branch__iexact=item.branch)
        DeletedProductSighting.objects.filter(handled, product_id=product_id).delete()
        ProductDeletionRequest.objects.filter(handled, product_id=product_id).exclude(status='restored').update(
            status='restored', error='', updated_at=timezone.now(),
        )

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'accepted',
        'product_id': product_id,
        'product_name': latest[restored[0].strip().casefold()].product_name,
        'branches': restored,
        'queued_branches': len(restored),
    }, status=202)


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def restore_deleted_product(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        if not isinstance(payload, dict):
            raise ValueError
        product_id = int(payload.get('product_id') or 0)
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'A valid product ID is required.'}, status=400)

    if product_id <= 0:
        return JsonResponse({'status': 'error', 'message': 'A valid product ID is required.'}, status=400)

    if 'branches' in payload:
        names = payload['branches'] if isinstance(payload['branches'], list) else []
        wanted = [str(name).strip() for name in names if str(name).strip()]
        if not wanted:
            return JsonResponse({'status': 'error', 'message': 'Tick at least one branch.'}, status=400)
        return restore_product_at_branches(product_id, wanted, request.user.get_username())

    with transaction.atomic():
        # Products deleted at one branch only come back through "branches".
        deletions = list(ProductDeletionRequest.objects.select_for_update().filter(
            product_id=product_id, branch_only=False,
        ))
        if not deletions:
            return JsonResponse({'status': 'error', 'message': 'No deletion history was found for this product.'}, status=404)

        source = ProductCatalog.objects.filter(
            branch__iexact='MAIN',
            product_id=product_id,
        ).first()
        if source is None:
            source = ProductCatalog.objects.filter(product_id=product_id).order_by('-updated_at', '-pk').first()

        latest_deletion = max(deletions, key=lambda item: item.updated_at)
        product_name = (source.product_name if source else '') or latest_deletion.product_name
        if not product_name.strip():
            return JsonResponse({'status': 'error', 'message': 'Product details are unavailable; the product cannot be restored.'}, status=409)

        product_code = (source.product_code if source else '') or latest_deletion.product_code
        barcode = (source.barcode if source else '') or latest_deletion.barcode
        selling_price = source.selling_price if source else latest_deletion.selling_price
        tax_rate = source.tax_rate if source else latest_deletion.tax_rate

        branch_targets = {item.branch for item in deletions}
        branch_targets.update(
            ProductCatalog.objects.exclude(branch__iexact='MAIN')
            .filter(product_id=product_id)
            .values_list('branch', flat=True)
        )
        if BRANCH_HEARTBEAT_DB_AVAILABLE:
            try:
                branch_targets.update(BranchHeartbeat.objects.values_list('branch', flat=True))
            except ProgrammingError:
                branch_targets.update(item['name'] for item in CONNECTED_BRANCHES.values())
        else:
            branch_targets.update(item['name'] for item in CONNECTED_BRANCHES.values())
        branch_targets.update(StockMovement.objects.exclude(branch='').values_list('branch', flat=True).distinct())
        branch_targets.update(StockTransfer.objects.exclude(branch='').values_list('branch', flat=True).distinct())
        branches_by_key = {}
        for target in branch_targets:
            target = str(target).strip()
            if target and target.casefold() not in {'main', 'unknown'}:
                branches_by_key.setdefault(target.casefold(), target)
        # A branch that keeps its own products gets it back only if it was this product there.
        not_here = Q(pk__in=[])
        for key in isolated_product_branches():
            own_names = [item.product_name for item in deletions if item.branch.strip().lower() == key]
            own_names += ProductCatalog.objects.filter(
                branch__iexact=key, product_id=product_id,
            ).values_list('product_name', flat=True)
            if not own_names or not all(names_match(name, product_name) for name in own_names):
                branches_by_key.pop(key, None)
                not_here |= Q(branch__iexact=key)
        branches = sorted(branches_by_key.values(), key=str.casefold)

        ProductCatalog.objects.update_or_create(
            branch='MAIN',
            product_id=product_id,
            defaults={
                'product_name': product_name,
                'product_code': product_code,
                'barcode': barcode,
                'selling_price': selling_price,
                'tax_rate': tax_rate,
                'branch_confirmed': True,
                'pending_product_creation': False,
            },
        )
        MainStockBalance.objects.get_or_create(
            product_id=product_id,
            defaults={'product_name': product_name, 'quantity': 0},
        )

        for branch in branches:
            catalog, _ = ProductCatalog.objects.select_for_update().get_or_create(
                branch=branch,
                product_id=product_id,
                defaults={
                    'product_name': product_name,
                    'product_code': product_code,
                    'barcode': barcode,
                    'available_quantity': 0,
                    'selling_price': selling_price,
                    'tax_rate': tax_rate,
                    'branch_confirmed': False,
                    'pending_product_creation': True,
                    'pending_stock_quantity': 0,
                },
            )
            catalog.product_name = product_name
            catalog.product_code = product_code
            catalog.barcode = barcode
            catalog.selling_price = selling_price
            catalog.tax_rate = tax_rate
            catalog.branch_confirmed = False
            catalog.pending_product_creation = True
            catalog.pending_stock_quantity = 0
            catalog.save(update_fields=[
                'product_name', 'product_code', 'barcode', 'selling_price', 'tax_rate',
                'branch_confirmed', 'pending_product_creation', 'pending_stock_quantity', 'updated_at',
            ])

        # Restored everywhere: no branch is kept off it any more.
        BranchProductRemoval.objects.filter(product_id=product_id).exclude(not_here).delete()
        DeletedProductSighting.objects.filter(product_id=product_id).exclude(not_here).delete()
        ProductDeletionRequest.objects.filter(product_id=product_id, branch_only=False).exclude(not_here).update(
            status='restored',
            error='',
            product_name=product_name,
            product_code=product_code,
            barcode=barcode,
            selling_price=selling_price,
            tax_rate=tax_rate,
            updated_at=timezone.now(),
        )

    invalidate_product_catalog_cache()
    return JsonResponse({
        'status': 'accepted',
        'product_id': product_id,
        'product_name': product_name,
        'branches': branches,
        'queued_branches': len(branches),
    }, status=202)


@csrf_exempt
def product_catalog_sync_disabled(request):
    return JsonResponse(
        {'status': 'disabled', 'message': 'Branch product catalog sync is no longer supported.'},
        status=410,
    )


@csrf_exempt
@gzip_page
def product_sync_inbox(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    server_time = timezone.now()
    products = without_deleted_products(ProductCatalog.objects.exclude(
        branch__iexact='MAIN',
    ).filter(
        branch_confirmed=True,
    ))
    since = parse_datetime(str(request.GET.get('since', '')).strip())
    full_snapshot = since is None
    if not full_snapshot:
        if timezone.is_naive(since):
            since = timezone.make_aware(since, timezone.get_current_timezone())
        products = products.filter(updated_at__gte=since - timedelta(seconds=3))
    # values() skips building ~tens of thousands of model objects on a full snapshot.
    changed_products = [
        {
            'branch': row['branch'],
            'product_id': row['product_id'],
            'product_name': row['product_name'],
            'product_code': row['product_code'],
            'barcode': row['barcode'],
            'available_quantity': str(row['available_quantity']),
            'selling_price': str(row['selling_price']),
            'tax_rate': str(row['tax_rate']),
        }
        for row in products.order_by().values(
            'branch', 'product_id', 'product_name', 'product_code', 'barcode',
            'available_quantity', 'selling_price', 'tax_rate',
        ).iterator(chunk_size=5000)
    ]
    return JsonResponse({
        'status': 'ok',
        'changed': bool(changed_products),
        'full': full_snapshot,
        'server_time': server_time.isoformat(),
        'products': changed_products,
    })


# Changes re-sent on every shared catalog request, to cover branch PC clocks that drift.
SHARED_CATALOG_OVERLAP = timedelta(minutes=10)


@csrf_exempt
@gzip_page
def shared_product_catalog(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    server_time = timezone.now()
    since = parse_datetime(str(request.GET.get('since', '')).strip())
    full_snapshot = since is None
    isolated = isolated_product_branches()
    requesting_branch = str(request.GET.get('branch', '')).strip().lower()
    products = without_deleted_products(ProductCatalog.objects.filter(branch_confirmed=True))
    if requesting_branch and requesting_branch in isolated:
        # A branch that keeps its own products gets only those, so website changes
        # to them (tax rate, name, cost) still reach it, but nothing from other branches.
        # A 0 tax on the website only means its POS rate has not been reported yet; the
        # branch POS overwrites its tax with what it is sent, so never send that 0 back.
        products = products.filter(branch__iexact=requesting_branch).exclude(tax_rate=0)
    else:
        # A removal at a branch with its own numbering says nothing about this catalog.
        removals = BranchProductRemoval.objects.order_by()
        for isolated_branch in isolated:
            removals = removals.exclude(branch__iexact=isolated_branch)
        products = products.exclude(product_id__in=removals.values('product_id'))
        for isolated_branch in isolated:
            products = products.exclude(branch__iexact=isolated_branch)
    products = products.order_by(
        Case(When(branch__iexact='MAIN', then=0), default=1, output_field=IntegerField()),
        'product_id',
        '-updated_at',
        'branch',
    )
    if not full_snapshot:
        if timezone.is_naive(since):
            since = timezone.make_aware(since, timezone.get_current_timezone())
        # `since` comes from the branch PC's own clock. A PC running fast would skip
        # changes (renames, prices) made just before it asked, and never get them. Never
        # trust a time past ours, and always send what changed in the last few minutes.
        since = min(since, server_time) - SHARED_CATALOG_OVERLAP
        changed_product_ids = ProductCatalog.objects.filter(
            branch_confirmed=True,
            updated_at__gte=since,
        ).values_list('product_id', flat=True).distinct()
        products = products.filter(product_id__in=changed_product_ids)

    shared_products = {}
    products = products.only(
        'branch', 'product_id', 'product_name', 'pending_product_name', 'product_code', 'barcode', 'selling_price', 'tax_rate',
        'pending_cost_price', 'updated_at',
    )
    renamed = set()
    for product in products.iterator(chunk_size=2000):
        entry = shared_products.setdefault(product.product_id, {
            'product_id': product.product_id,
            'product_name': product.product_name,
            'product_code': product.product_code,
            'barcode': product.barcode,
            'selling_price': str(product.selling_price),
            'tax_rate': str(product.tax_rate),
        })
        # A name changed on the website wins over any POS-reported name, so every
        # branch - including one that was offline - pulls the new name.
        if product.pending_product_name and product.product_id not in renamed:
            entry['product_name'] = product.pending_product_name
            renamed.add(product.product_id)
        # Cost is only sent while a cost saved on the website is waiting, so a branch's
        # own cost is never replaced by another branch's.
        if product.pending_cost_price is not None and 'cost_price' not in entry:
            entry['cost_price'] = str(product.pending_cost_price)

    return JsonResponse({
        'status': 'ok',
        'changed': bool(shared_products),
        'full': full_snapshot,
        'server_time': server_time.isoformat(),
        'products': list(shared_products.values()),
    })


@csrf_exempt
def publish_product_catalog(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
        products = payload.get('products', [])
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    if not isinstance(products, list):
        return JsonResponse({'status': 'error', 'message': 'Products must be a list.'}, status=400)

    parsed_items = []
    missing_tax_product_ids = set()
    for item in products:
        if not isinstance(item, dict):
            continue
        try:
            product_id = int(item.get('product_id'))
            available_quantity = Decimal(str(item.get('available_quantity', 0) or 0))
            selling_price = Decimal(str(item.get('selling_price', 0) or 0))
            raw_tax_rate = item.get('tax_rate')
            tax_rate = None if raw_tax_rate is None or str(raw_tax_rate).strip() == '' else Decimal(str(raw_tax_rate))
        except (TypeError, ValueError, InvalidOperation):
            continue
        if tax_rate is None:
            missing_tax_product_ids.add(product_id)
        parsed_items.append((item, product_id, available_quantity, selling_price, tax_rate))

    # One query for every missing tax rate instead of one query per product.
    fallback_tax_rates = {}
    if missing_tax_product_ids:
        for fallback_id, fallback_tax in ProductCatalog.objects.filter(
            product_id__in=missing_tax_product_ids,
        ).order_by('product_id', '-updated_at', '-id').values_list('product_id', 'tax_rate'):
            fallback_tax_rates.setdefault(fallback_id, fallback_tax)

    catalog_rows = []
    for item, product_id, available_quantity, selling_price, tax_rate in parsed_items:
        if tax_rate is None:
            tax_rate = fallback_tax_rates.get(product_id)
            if tax_rate is None:
                tax_rate = Decimal('0')
        product_name = str(item.get('product_name', '')).strip()
        if product_id <= 0 or not product_name:
            continue
        catalog_rows.append(ProductCatalog(
            branch=str(item.get('branch', 'MAIN')).strip() or 'MAIN',
            product_id=product_id,
            product_name=product_name,
            product_code=str(item.get('product_code', '')).strip(),
            barcode=str(item.get('barcode', '')).strip(),
            available_quantity=available_quantity,
            selling_price=selling_price,
            branch_confirmed=True,
            tax_rate=tax_rate,
            pending_price_update=False,
            pending_selling_price=None,
            pending_product_creation=False,
            updated_at=timezone.now(),
        ))

    deleted_ids = {
        row_branch: set(deleted_at_branch(row_branch).values_list('product_id', flat=True))
        for row_branch in {row.branch for row in catalog_rows}
    }
    catalog_rows = [row for row in catalog_rows if row.product_id not in deleted_ids[row.branch]]
    # The Main PC keeps an old copy of every branch's list and sends it again when it starts.
    # A product taken off a branch must not come back that way; only the branch's own stock
    # snapshot can show that it is really there.
    taken_off = {
        (removed_branch.strip().casefold(), product_id)
        for removed_branch, product_id in BranchProductRemoval.objects.filter(
            status='completed', product_id__in={row.product_id for row in catalog_rows},
        ).order_by().values_list('branch', 'product_id')
    } if catalog_rows else set()
    catalog_rows = [row for row in catalog_rows if (row.branch.strip().casefold(), row.product_id) not in taken_off]
    received_count = len(catalog_rows)

    # Skip rows whose stored values are already identical. Re-upserting them only
    # bumped updated_at, which made every branch re-download and re-apply those
    # products on its next shared-catalog poll (and echoed back into the inbox).
    compare_fields = (
        'product_name', 'product_code', 'barcode', 'available_quantity', 'selling_price', 'tax_rate',
    )
    if catalog_rows:
        existing_state = {}
        for row in ProductCatalog.objects.filter(
            product_id__in={row.product_id for row in catalog_rows},
            branch__in={row.branch for row in catalog_rows},
        ).values('branch', 'product_id', 'branch_confirmed', 'pending_price_update', 'pending_product_creation', 'pending_product_name', *compare_fields):
            existing_state[(row['branch'], row['product_id'])] = row
        changed_rows = []
        for row in catalog_rows:
            current = existing_state.get((row.branch, row.product_id))
            pending_name = current['pending_product_name'] if current is not None else ''
            if pending_name:
                # A name edited on the website wins until the POS reports it back.
                # Branch rows published by the Main PC are copies of website data,
                # so only that branch's own stock snapshot may confirm its rename.
                if names_match(row.product_name, pending_name) and row.branch.casefold() == 'main':
                    row.pending_product_name = ''
                else:
                    row.product_name = pending_name
                    row.pending_product_name = pending_name
            if (
                current is not None
                and current['branch_confirmed']
                and not current['pending_price_update']
                and not current['pending_product_creation']
                and current['pending_product_name'] == row.pending_product_name
                and all(current[field] == getattr(row, field) for field in compare_fields)
            ):
                continue
            changed_rows.append(row)
        catalog_rows = changed_rows

    for attempt in range(5):
        if not catalog_rows:
            break
        try:
            with transaction.atomic():
                ProductCatalog.objects.bulk_create(
                    catalog_rows,
                    update_conflicts=True,
                    update_fields=[
                        'product_name', 'product_code', 'barcode', 'available_quantity',
                        'selling_price', 'branch_confirmed', 'tax_rate', 'pending_price_update',
                        'pending_selling_price', 'pending_product_creation', 'pending_product_name', 'updated_at',
                    ],
                    unique_fields=['branch', 'product_id'],
                    batch_size=500,
                )
            break
        except OperationalError as error:
            if 'locked' not in str(error).lower() or attempt == 4:
                return JsonResponse({'status': 'error', 'message': 'Product catalog database is busy. Please retry in a moment.'}, status=503)
            time.sleep(0.25 * (attempt + 1))

    return JsonResponse({'status': 'ok', 'updated': len(catalog_rows), 'received': received_count})


@csrf_exempt
@retry_on_database_lock
def complete_sales_report(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    request_id = str(payload.get('report_id', '')).strip()
    if not request_id:
        return JsonResponse({'status': 'error', 'message': 'Missing report_id'}, status=400)

    try:
        report = SalesReportRequest.objects.get(request_id=request_id)
    except SalesReportRequest.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Report request not found'}, status=404)

    report.status = 'printed' if payload.get('success') else 'failed'
    report.row_count = int(payload.get('row_count') or 0)
    report.error_message = str(payload.get('error') or '')
    report.completed_at = timezone.now()
    report.save(update_fields=['status', 'row_count', 'error_message', 'completed_at'])
    return JsonResponse({'status': 'ok', 'report': report_payload(report)})


@csrf_exempt
@retry_on_database_lock
def complete_stock_transfer(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    transfer_id = str(payload.get('transfer_id', '')).strip()
    branch = str(payload.get('branch', '')).strip()
    if not transfer_id or not branch:
        return JsonResponse({'status': 'error', 'message': 'Transfer ID and branch are required.'}, status=400)

    try:
        transfer = StockTransfer.objects.get(transfer_id=transfer_id)
    except StockTransfer.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Transfer not found.'}, status=404)

    if not transfer.branch.casefold() == branch.casefold():
        return JsonResponse({'status': 'error', 'message': 'Transfer branch does not match.'}, status=403)

    if payload.get('success') and transfer.target_quantity is not None:
        # Balances the branch read back from Quantum after the stock take, for the report.
        reported = {}
        for key, field in (('branch_quantity', 'after_branch_quantity'), ('movement_balance', 'after_movement_balance')):
            try:
                if payload.get(key) not in (None, ''):
                    reported[field] = Decimal(str(payload.get(key))).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            except (InvalidOperation, ValueError):
                pass
        if reported:
            StockTransfer.objects.filter(pk=transfer.pk).update(**reported)
            for field, value in reported.items():
                setattr(transfer, field, value)

    if payload.get('success'):
        if transfer.status != 'completed':
            with transaction.atomic():
                catalog, created = get_or_create_branch_catalog(
                    transfer.branch,
                    transfer.product_id,
                    {
                        'product_name': transfer.product_name,
                        'available_quantity': transfer.quantity,
                    },
                )
                is_stock_take = transfer.target_quantity is not None
                applied_quantity = transfer.target_quantity
                if is_stock_take and transfer.after_branch_quantity is not None:
                    # POSViewer 1.49+ applies the live balance and reports what it set.
                    applied_quantity = transfer.after_branch_quantity
                if is_stock_take:
                    catalog.product_name = transfer.product_name or catalog.product_name
                    catalog.available_quantity = applied_quantity
                    if transfer.after_movement_balance is not None:
                        catalog.pos_movement_balance = transfer.after_movement_balance
                    movement_source = f'{transfer.created_by or "System"} (stock take)'
                    legacy_movement_exists = StockMovement.objects.filter(
                        branch__iexact=transfer.branch,
                        product_id=transfer.product_id,
                        movement_type='stocktake',
                        quantity=applied_quantity,
                        source=movement_source,
                        created_at__gte=transfer.created_at - timedelta(seconds=10),
                        created_at__lte=transfer.created_at + timedelta(seconds=10),
                    ).exists()
                    if not legacy_movement_exists:
                        StockMovement.objects.create(
                            branch=transfer.branch,
                            product_id=transfer.product_id,
                            product_name=transfer.product_name,
                            movement_type='stocktake',
                            quantity=applied_quantity,
                            source=movement_source,
                            reference=transfer.reference,
                        )
                elif not created and not transfer.branch_stock_applied:
                    catalog.product_name = transfer.product_name or catalog.product_name
                    catalog.available_quantity += transfer.quantity
                elif created:
                    catalog.product_name = transfer.product_name or catalog.product_name
                    catalog.available_quantity = transfer.quantity
                applied_stock = created or not transfer.branch_stock_applied
                if not is_stock_take and applied_stock:
                    movement_date = timezone.localdate()
                    if catalog.pos_movement_date != movement_date:
                        catalog.pos_movement_date = movement_date
                        catalog.pos_sold_quantity = Decimal('0')
                        catalog.pos_received_quantity = Decimal('0')
                    catalog.pos_received_quantity = (catalog.pos_received_quantity or Decimal('0')) + transfer.quantity
                    StockMovement.objects.create(
                        branch=transfer.branch,
                        product_id=transfer.product_id,
                        product_name=transfer.product_name,
                        movement_type='received',
                        quantity=transfer.quantity,
                        source=transfer_movement_source(transfer),
                        reference=transfer.reference,
                    )
                if is_stock_take or applied_stock:
                    catalog.pending_stock_adjustment = True
                    catalog.pending_stock_quantity = catalog.available_quantity
                    update_fields = ['product_name', 'available_quantity', 'pending_stock_adjustment', 'pending_stock_quantity', 'updated_at']
                    if not is_stock_take and applied_stock:
                        update_fields.extend(['pos_movement_date', 'pos_sold_quantity', 'pos_received_quantity'])
                    if is_stock_take and transfer.after_movement_balance is not None:
                        update_fields.append('pos_movement_balance')
                    catalog.save(update_fields=update_fields)
                transfer.status = 'completed'
                transfer.completed_at = transfer.completed_at or timezone.now()
                transfer.retry_count = 0
                transfer.retry_after = None
                transfer.branch_stock_applied = True
                transfer.save(update_fields=[
                    'status', 'completed_at', 'claimed_at', 'retry_count',
                    'retry_after', 'branch_stock_applied',
                ])
    elif transfer.status != 'completed':
        transfer.retry_count += 1
        transfer.last_error = str(payload.get('error') or 'The branch could not apply it.').strip()[:500]
        if transfer.retry_count >= 6:
            transfer.status = 'failed'
            transfer.claimed_at = None
            transfer.retry_after = None
            transfer.completed_at = transfer.completed_at or timezone.now()
            transfer.save(update_fields=['status', 'claimed_at', 'retry_count', 'retry_after', 'completed_at', 'last_error'])
        else:
            retry_minutes = min(60, 5 * (2 ** min(transfer.retry_count - 1, 4)))
            transfer.status = 'pending'
            transfer.claimed_at = None
            transfer.retry_after = timezone.now() + timedelta(minutes=retry_minutes)
            transfer.save(update_fields=['status', 'claimed_at', 'retry_count', 'retry_after', 'last_error'])

    return JsonResponse({'status': 'ok', 'transfer': transfer_payload(transfer)})


@csrf_exempt
def branch_status(request):
    """Register a branch heartbeat or list branches currently online."""
    now = time.time()

    if request.method == 'POST':
        try:
            payload = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

        branch = str(payload.get('branch', '')).strip()
        device_role = str(payload.get('device_role', '')).strip()
        if not branch or device_role.casefold() != 'branch pc':
            return JsonResponse({'status': 'error', 'message': 'A saved branch name and Branch PC device role are required.'}, status=400)

        global BRANCH_HEARTBEAT_DB_AVAILABLE
        if BRANCH_HEARTBEAT_DB_AVAILABLE:
            try:
                BranchHeartbeat.objects.update_or_create(
                    branch__iexact=branch,
                    defaults={
                        'branch': branch,
                        'last_seen': timezone.now(),
                        'device_role': 'Branch PC',
                    },
                )
            except ProgrammingError:
                BRANCH_HEARTBEAT_DB_AVAILABLE = False
        if not BRANCH_HEARTBEAT_DB_AVAILABLE:
            CONNECTED_BRANCHES[branch.lower()] = {
                'name': branch,
                'last_seen': now,
                'device_role': 'Branch PC',
            }
        return JsonResponse({'status': 'online', 'branch': branch})

    if request.method == 'GET':
        if BRANCH_HEARTBEAT_DB_AVAILABLE:
            try:
                stale_before = timezone.now() - timedelta(seconds=BRANCH_ONLINE_SECONDS)
                branches = [
                    {
                        'name': branch.branch,
                        'last_seen': branch.last_seen.timestamp(),
                        'device_role': branch.device_role,
                        'online': True,
                    }
                    for branch in BranchHeartbeat.objects.filter(last_seen__gt=stale_before)
                ]
            except ProgrammingError:
                BRANCH_HEARTBEAT_DB_AVAILABLE = False
        if not BRANCH_HEARTBEAT_DB_AVAILABLE:
            branches = [
                {**branch, 'online': True}
                for branch in CONNECTED_BRANCHES.values()
                if now - branch['last_seen'] <= BRANCH_ONLINE_SECONDS
            ]
        response_data = {'status': 'ok'}
        # Branches hidden on the Settings page are left out of every page's branch list.
        hidden = hidden_main_stock_branches()
        branches = [branch for branch in branches if str(branch['name']).strip().lower() not in hidden]
        response_data['hidden_branches'] = sorted(hidden)
        response_data.update({'branches': branches, 'count': len(branches), 'online_count': len(branches)})
        return JsonResponse(response_data)

    return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)


@csrf_exempt
def favicon(request):
    """Favicon endpoint - returns empty response"""
    return HttpResponse('', content_type='image/x-icon')


@csrf_exempt
def health_check(request):
    return JsonResponse({
        'status': 'ok',
        'service': 'Lora API Gateway',
        'message': 'Django gateway is running.'
    })


def cleanup_stale_pending_transfers(now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(hours=1)
    stale_transfers = StockTransfer.objects.filter(
        status='pending',
    ).filter(
        Q(retry_count__gte=6, retry_after__lt=cutoff)
        | Q(retry_count__gte=6, retry_after__isnull=True, created_at__lt=cutoff)
        | Q(created_at__lt=now - timedelta(days=1), retry_after__isnull=True)
    )
    if not stale_transfers.exists():
        return 0

    stale_transfers.update(
        status='failed',
        claimed_at=None,
        retry_after=None,
        completed_at=timezone.now(),
    )
    return stale_transfers.count()


def claim_next_stock_transfer(branch_name=''):
    claimed = claim_stock_transfers(branch_name, 1)
    return claimed[0] if claimed else None


def claim_stock_transfers(branch_name='', limit=1, include_repairs=False):
    """Claim up to ``limit`` of the oldest pending transfers, in order. Stops at the first one
    another poll claimed less than two minutes ago, so transfers are still applied in order."""
    now = timezone.now()
    cleanup_stale_pending_transfers(now)
    stale_before = now - timedelta(minutes=2)
    StockTransfer.objects.filter(
        status='processing',
        created_at__lt=stale_before,
    ).update(status='pending', claimed_at=None)
    transfer_query = StockTransfer.objects.filter(status='pending').filter(
        Q(retry_after__isnull=True) | Q(retry_after__lte=now),
    ).order_by('created_at')
    if branch_name:
        transfer_query = transfer_query.filter(branch__iexact=branch_name)
    if not include_repairs:
        transfer_query = transfer_query.filter(repair_of='')
    with transaction.atomic():
        claimed = []
        for transfer in transfer_query.select_for_update()[:max(1, limit)]:
            if transfer.claimed_at is not None and transfer.claimed_at >= stale_before:
                break
            claimed.append(transfer)
        if claimed:
            StockTransfer.objects.filter(pk__in=[transfer.pk for transfer in claimed]).update(claimed_at=now)
            for transfer in claimed:
                transfer.claimed_at = now
    return claimed


@csrf_exempt
def pending_stock_transfers(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)

    branch_name = request.GET.get('branch', '').strip()
    if not branch_name:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)

    # POSViewer 1.48+ asks for several at a time (a movement adjustment is thousands of
    # products); older versions ask for one.
    try:
        limit = min(max(int(request.GET.get('limit', 1)), 1), 50)
    except (TypeError, ValueError):
        limit = 1
    transfers = claim_stock_transfers(branch_name, limit, include_repairs=request.GET.get('live') == '1')
    return JsonResponse({
        'status': 'ok',
        'branch_filter': branch_name,
        'pending_transfers': [transfer_payload(item) for item in transfers],
    })


@csrf_exempt
def branch_sync(request):
    """
    TRIGGER SYSTEM FOR BRANCH DELETIONS

    GET: Branch polls for pending deletions
    POST: Branch notifies of deletion completion (from branch cancel)
    """
    cleanup_queues()

    if request.method == 'GET':
        branch_name = request.GET.get('branch', '').strip()
        queue_due_sales_reports(branch_name)

        if not branch_name:
            ProductCatalog.objects.filter(
                Q(pending_price_update=True)
                | Q(pending_product_creation=True)
                | Q(pending_stock_adjustment=True)
            ).update(
                pending_price_update=False,
                pending_selling_price=None,
                pending_product_creation=False,
                pending_stock_quantity=0,
                pending_stock_adjustment=False,
                updated_at=timezone.now(),
            )
            pending_price_updates = []
            pending_product_creations = []
        else:
            pending_price_updates = list(ProductCatalog.objects.filter(
                branch__iexact=branch_name,
                pending_price_update=True,
                pending_selling_price__isnull=False,
            ).values('branch', 'product_id', 'product_name', 'pending_selling_price'))
            pending_product_creations = list(ProductCatalog.objects.filter(
                branch__iexact=branch_name,
                pending_product_creation=True,
            ).values('branch', 'product_id', 'product_name', 'product_code', 'barcode', 'pending_stock_quantity', 'selling_price', 'tax_rate', 'cost_price'))

        pending_query = DeletionRecord.objects.filter(status='pending')
        if branch_name:
            pending_query = pending_query.filter(branch__iexact=branch_name)
        with transaction.atomic():
            pending_records = list(pending_query.select_for_update())
            for record in pending_records:
                record.status = 'processing'
                record.save(update_fields=['status'])
        pending = [record_payload(item) for item in pending_records]

        report_query = SalesReportRequest.objects.filter(status='pending')
        if branch_name:
            report_query = report_query.filter(branch__iexact=branch_name)
        with transaction.atomic():
            reports = list(report_query.select_for_update())
            for report in reports:
                report.status = 'processing'
                report.save(update_fields=['status'])

        # POSViewer 1.50+ says live=1: it understands fix commands, so they count here too.
        # (1.49 only asked for them after something else was pending, so a queue of nothing
        # but fixes was never picked up.)
        transfers = claim_stock_transfers(branch_name, 1, include_repairs=request.GET.get('live') == '1')

        pending_product_deletions = list(ProductDeletionRequest.objects.filter(
            branch__iexact=branch_name,
            status='pending',
        ).exclude(
            product_id__in=ProductCatalog.objects.filter(
                branch__iexact=branch_name,
                pending_product_creation=True,
            ).values('product_id'),
        ).values('id', 'branch', 'product_id', 'product_name'))
        # Branch-only removals ride on the same channel; a negative id marks them on completion.
        pending_product_deletions += [
            {**row, 'id': -row['id']}
            for row in BranchProductRemoval.objects.filter(
                branch__iexact=branch_name,
                status='pending',
            ).order_by('id').values('id', 'branch', 'product_id', 'product_name')[:BRANCH_PRODUCT_REMOVAL_BATCH]
        ]
        with transaction.atomic():
            reprint = InvoiceReprintRequest.objects.select_for_update().filter(
                branch__iexact=branch_name,
                status='pending',
            ).order_by('requested_at').first()
            reprints = []
            if reprint:
                reprint.status = 'processing'
                reprint.save(update_fields=['status'])
                reprints.append(reprint)

        return JsonResponse({
            'status': 'ok',
            'service': 'branch_sync_trigger',
            'branch_filter': branch_name,
            'pending_deletions': pending,
            'count': len(pending),
            'pending_reports': [report_payload(item) for item in reports],
            'pending_transfers': [transfer_payload(item) for item in transfers],
            'pending_price_updates': [
                {
                    'branch': item['branch'],
                    'product_id': item['product_id'],
                    'product_name': item['product_name'],
                    'selling_price': str(item['pending_selling_price']),
                }
                for item in pending_price_updates
            ],
            'pending_product_creations': [
                {
                    'branch': item['branch'],
                    'product_id': item['product_id'],
                    'product_name': item['product_name'],
                    'product_code': item['product_code'],
                    'barcode': item['barcode'],
                    'initial_quantity': str(item['pending_stock_quantity'] or 0),
                    'selling_price': str(item['selling_price']),
                    'tax_rate': str(item['tax_rate']),
                    'cost_price': str(item['cost_price']) if item['cost_price'] is not None else '',
                }
                for item in pending_product_creations
            ],
            'pending_product_deletions': [
                {
                    'request_id': item['id'],
                    'branch': item['branch'],
                    'product_id': item['product_id'],
                    'product_name': item['product_name'],
                }
                for item in pending_product_deletions
            ],
            'pending_invoice_reprints': [
                {'request_id': item.request_id, 'branch': item.branch, 'invoice': item.invoice}
                for item in reprints
            ],
            'message': f'Found {len(pending)} deletion(s) to process'
        })

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    invoice = payload.get('invoice')
    product_id = payload.get('product_id')
    entry_no = payload.get('entry_no')
    branch = payload.get('branch', 'unknown')
    deleted = payload.get('deleted', False)

    if not invoice or not deleted:
        return JsonResponse({
            'status': 'error',
            'message': 'Missing required fields: invoice, deleted=true'
        }, status=400)

    deletion_id = f"{branch}_{invoice}_{product_id}_{entry_no}_{int(time.time()*1000)}"
    deletion_record = DeletionRecord.objects.create(
        deletion_id=deletion_id,
        branch=branch,
        invoice=str(invoice),
        product_id=str(product_id) if product_id is not None else None,
        entry_no=str(entry_no) if entry_no is not None else '',
        action=payload.get('action', 'delete'),
        status='pending',
        source='branch_cancel',
        message=f'Branch {branch} cancelled invoice {invoice}',
    )

    return JsonResponse({
        'status': 'accepted',
        'message': f'Deletion request queued for invoice {invoice}',
        'deletion_id': deletion_record.deletion_id,
        'queue_size': DeletionRecord.objects.filter(status='pending').count()
    }, status=202)


QUEUE_CANCELLABLE_STATUSES = ('scheduled', 'pending')


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def cancel_queue_item(request):
    """Cancel a return, sales report or invoice reprint that no branch has picked up yet."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    item_type = str(payload.get('type', '')).strip()
    item_id = str(payload.get('id', '')).strip()
    models_by_type = {
        'cancellation': (DeletionRecord, 'deletion_id'),
        'sales_report': (SalesReportRequest, 'request_id'),
        'invoice_reprint': (InvoiceReprintRequest, 'request_id'),
    }
    if item_type not in models_by_type or not item_id:
        return JsonResponse({'status': 'error', 'message': 'Choose a queued item to cancel.'}, status=400)

    model, key = models_by_type[item_type]
    now = timezone.now()
    note = f'Cancelled on the website by {request.user.get_username()}'
    fields = {'status': 'cancelled'}
    if model is DeletionRecord:
        fields.update(confirmation_timestamp=now, message=note)
    else:
        fields.update(completed_at=now, error_message=note)
    # Only items still waiting: a branch claims them by moving them to "processing",
    # so this cannot cancel something a branch is already printing.
    with transaction.atomic():
        cancelled = model.objects.filter(**{key: item_id}, status__in=QUEUE_CANCELLABLE_STATUSES).update(**fields)
    if not cancelled:
        item = model.objects.filter(**{key: item_id}).first()
        if item is None:
            return JsonResponse({'status': 'error', 'message': 'That item was not found.'}, status=404)
        return JsonResponse({
            'status': 'error',
            'message': 'Too late to cancel: the branch has already received it.' if item.status == 'processing'
            else f'It can no longer be cancelled (it is {item.status}).',
        }, status=409)
    return JsonResponse({'status': 'ok', 'type': item_type, 'id': item_id})


@csrf_exempt
def main_sync(request):
    """
    MAIN SYNC ENDPOINT - Main database sends deletions to branches via trigger

    POST: Main requests branch to delete (triggered by cancellation)
    GET: Main checks deletion status
    """
    cleanup_queues()

    if request.method == 'GET':
        queue_due_sales_reports()
        pending = [record_payload(item) for item in DeletionRecord.objects.filter(status__in=['pending', 'processing'])]
        processed = [record_payload(item) for item in DeletionRecord.objects.filter(status='processed').order_by('-confirmation_timestamp')[:10]]
        failed = [record_payload(item) for item in DeletionRecord.objects.filter(status__in=['failed', 'cancelled']).order_by('-confirmation_timestamp')[:10]]
        pending_reports = [report_payload(item) for item in SalesReportRequest.objects.filter(status__in=['scheduled', 'pending', 'processing']).order_by('-requested_at')[:20]]
        completed_reports = [report_payload(item) for item in SalesReportRequest.objects.filter(status__in=['printed', 'failed', 'cancelled']).order_by('-completed_at')[:20]]
        reprints = list(InvoiceReprintRequest.objects.filter(status__in=['pending', 'processing']).order_by('-requested_at')[:20]) + list(
            InvoiceReprintRequest.objects.filter(status__in=['completed', 'failed', 'cancelled']).order_by('-completed_at')[:10]
        )
        queue = [
            {
                'type': 'cancellation',
                'id': item['id'],
                'branch': item['branch'],
                'label': f"Cancellation {item['invoice']}",
                'detail': 'Whole invoice',
                'status': item['status'],
                'timestamp': item['timestamp'],
                'completed_at': item['confirmation_timestamp'],
            }
            for item in pending + processed + failed
        ] + [
            {
                'type': 'sales_report',
                'id': item['id'],
                'branch': item['branch'],
                'label': 'Sales report',
                'detail': item['report_date'],
                'status': item['status'],
                'timestamp': item['requested_at'],
                'scheduled_at': item['scheduled_at'],
                'completed_at': item['completed_at'],
            }
            for item in pending_reports + completed_reports
        ] + [
            {
                'type': 'invoice_reprint',
                'id': item.request_id,
                'branch': item.branch,
                'label': f'Reprint {item.invoice}',
                'detail': 'Invoice reprint',
                'status': item.status,
                'timestamp': item.requested_at.timestamp(),
                'completed_at': item.completed_at.timestamp() if item.completed_at else None,
            }
            for item in reprints
        ]
        for item in queue:
            item['cancellable'] = item['status'] in QUEUE_CANCELLABLE_STATUSES
        queue.sort(key=lambda item: item['timestamp'], reverse=True)

        response = JsonResponse({
            'status': 'ok',
            'service': 'main_sync_trigger',
            'pending_deletions': pending,
            'pending_count': DeletionRecord.objects.filter(status__in=['pending', 'processing']).count(),
            'recently_processed': processed,
            'processed_count': DeletionRecord.objects.filter(status='processed').count(),
            'queue': queue[:40],
        })
        response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return response

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    invoice = payload.get('invoice')
    product_id = payload.get('product_id')
    entry_no = payload.get('entry_no')
    branch = payload.get('branch')
    deleted_from_main = payload.get('deleted_from_main', False)

    if not invoice:
        return JsonResponse({
            'status': 'error',
            'message': 'Missing required field: invoice'
        }, status=400)

    deletion_id = f"MAIN_{branch}_{invoice}_{product_id}_{entry_no}_{int(time.time()*1000)}"
    deletion_record = DeletionRecord.objects.create(
        deletion_id=deletion_id,
        branch=str(branch or ''),
        invoice=str(invoice),
        product_id=str(product_id) if product_id is not None else None,
        entry_no=str(entry_no) if entry_no is not None else '',
        status='pending',
        source='main_cancellation',
        deleted_from_main=deleted_from_main,
        message=f'Main cancelled invoice {invoice} - DELETE FROM ALL BRANCHES',
    )

    return JsonResponse({
        'status': 'triggered',
        'message': f'Deletion trigger issued for invoice {invoice} on branch {branch}',
        'deletion_id': deletion_record.deletion_id,
        'queue_size': DeletionRecord.objects.filter(status='pending').count()
    }, status=202)


@csrf_exempt
@retry_on_database_lock
def confirm_deletion(request):
    """
    CONFIRMATION ENDPOINT - Branch confirms deletion was successful

    POST: Branch sends confirmation that deletion succeeded
    """
    cleanup_queues()

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)

    deletion_id = payload.get('deletion_id')
    deleted_rows_raw = payload.get('deleted_rows', 0)
    try:
        deleted_rows = int(deleted_rows_raw)
    except (TypeError, ValueError):
        deleted_rows = 0
    branch = payload.get('branch')
    success_flag = payload.get('success')
    success = bool(success_flag) if success_flag is not None else deleted_rows > 0
    deleted_by = str(
        payload.get('deleted_by') or payload.get('username') or payload.get('user_number') or ''
    ).strip()
    approval_pending = bool(payload.get('approval_pending', False))
    receipt_products = payload.get('receipt_products') or []
    receipt_total = payload.get('receipt_total')

    if not deletion_id:
        return JsonResponse({
            'status': 'error',
            'message': 'Missing deletion_id'
        }, status=400)

    with transaction.atomic():
        try:
            deletion_record = DeletionRecord.objects.select_for_update().get(deletion_id=deletion_id)
        except DeletionRecord.DoesNotExist:
            return JsonResponse({
                'status': 'error',
                'message': f'Deletion ID {deletion_id} not found in queue'
            }, status=404)

        deletion_record.status = (
            'processing' if approval_pending else
            'processed' if success and deleted_rows > 0 else
            'failed'
        )
        deletion_record.deleted_rows = deleted_rows
        if deleted_by and not deletion_record.deleted_by:
            deletion_record.deleted_by = deleted_by
        deletion_record.confirmed_branch = branch
        deletion_record.confirmation_timestamp = None if approval_pending else timezone.now()
        if deletion_record.status == 'failed':
            deletion_record.message = f'{deletion_record.message} Branch matched no invoice rows.'
        deletion_record.receipt_products = json.dumps(receipt_products)
        try:
            deletion_record.receipt_total = Decimal(str(receipt_total or '0'))
        except InvalidOperation:
            deletion_record.receipt_total = Decimal('0')
        deletion_record.save(update_fields=[
            'status', 'deleted_rows', 'deleted_by', 'confirmed_branch', 'confirmation_timestamp', 'receipt_products', 'receipt_total'
        ])

    return JsonResponse({
        'status': 'awaiting_approval' if approval_pending else deletion_record.status,
        'message': (
            f'Cancellation submitted for POS approval: {deleted_rows} row(s)'
            if approval_pending else f'Deletion {deletion_record.status}: {deleted_rows} row(s) deleted'
        ),
        'deletion_id': deletion_id,
        'branch': branch
    })


# ---------------------------------------------------------------------------
# Quantum POS users and shifts, managed for every branch from one page.
# ---------------------------------------------------------------------------

POS_COMMAND_EXPIRY_DAYS = 7
POS_SHIFT_DAYS = 7
POS_SHIFT_HISTORY_DAYS = 400


def pos_command_public_payload(command):
    try:
        payload = json.loads(command.payload or '{}')
    except json.JSONDecodeError:
        payload = {}
    payload.pop('password', None)
    return {
        'id': command.command_id,
        'branch': command.branch,
        'action': command.action,
        'action_label': command.get_action_display(),
        'username': command.username,
        'details': payload,
        'status': command.status,
        'error': command.error,
        'created_by': command.created_by,
        'created_at': command.created_at.isoformat() if command.created_at else None,
        'completed_at': command.completed_at.isoformat() if command.completed_at else None,
    }


def wipe_pos_command_password(command):
    try:
        payload = json.loads(command.payload or '{}')
    except json.JSONDecodeError:
        payload = {}
    if 'password' in payload:
        payload.pop('password')
        payload['password_changed'] = True
        command.payload = json.dumps(payload)


def expire_pos_commands():
    cutoff = timezone.now() - timedelta(days=POS_COMMAND_EXPIRY_DAYS)
    for command in PosUserCommand.objects.filter(status='pending', created_at__lt=cutoff):
        wipe_pos_command_password(command)
        command.status = 'failed'
        command.error = f'Expired: the branch did not collect it within {POS_COMMAND_EXPIRY_DAYS} days.'
        command.completed_at = timezone.now()
        command.save(update_fields=['payload', 'status', 'error', 'completed_at'])


def queue_pos_command(branch, action, username, payload, created_by, replaces=()):
    """Queue a command, cancelling older pending ones it makes pointless."""
    replaces = set(replaces) | {action}
    for old in PosUserCommand.objects.filter(branch__iexact=branch, username__iexact=username, status='pending', action__in=replaces):
        if action in ('close_shift', 'open_shift'):
            try:
                old_payload = json.loads(old.payload or '{}')
            except json.JSONDecodeError:
                old_payload = {}
            if (old_payload.get('shift_name'), old_payload.get('shift_date')) != (payload.get('shift_name'), payload.get('shift_date')):
                continue
        wipe_pos_command_password(old)
        old.status = 'cancelled'
        old.error = 'Replaced by a newer change.'
        old.completed_at = timezone.now()
        old.save(update_fields=['payload', 'status', 'error', 'completed_at'])
    return PosUserCommand.objects.create(
        command_id=uuid.uuid4().hex,
        branch=branch,
        action=action,
        username=username,
        payload=json.dumps(payload),
        created_by=created_by,
    )


MIDNIGHT_SHIFT_CLOSER = 'Lora (midnight close)'
SHIFT_TIME_ZONE = os.environ.get('LORA_SHIFT_TIME_ZONE', getattr(settings, 'WHATSAPP_STOCK_TIME_ZONE', 'Africa/Harare'))


def queue_midnight_shift_closes(branch):
    """Close every non-admin shift once its day is over (at midnight, branch time).

    The till looks up the shift for today's date, so the same user simply starts a
    new shift the next morning. Quantum's till dates a shift started after midnight,
    but before the day's first shift, with yesterday's date: those stay open until
    the first shift starts so a night cashier is not closed out straight away.
    """
    try:
        local_now = timezone.now().astimezone(ZoneInfo(SHIFT_TIME_ZONE))
    except (ZoneInfoNotFoundError, ValueError):
        local_now = timezone.localtime()
    today = int(local_now.strftime('%Y%m%d'))
    yesterday = int((local_now.date() - timedelta(days=1)).strftime('%Y%m%d'))
    now_hhmm = local_now.hour * 100 + local_now.minute
    branch_shifts = BranchShift.objects.filter(branch__iexact=branch)
    open_shifts = list(branch_shifts.filter(is_closed=False, shift_date__lt=today))
    if not open_shifts:
        return 0
    admins = {name.lower() for name in BranchPosUser.objects.filter(branch__iexact=branch, is_admin=True).values_list('username', flat=True)}
    first_start = branch_shifts.filter(start_time__gte=400).aggregate(first=Min('start_time'))['first'] or 600
    # Try again a while later if the shift is still open (an older POSViewer did not close it).
    recent = timezone.now() - timedelta(hours=2)
    queued = 0
    for shift in open_shifts:
        if shift.username.lower() in admins:
            continue
        if now_hhmm < first_start and shift.shift_date == yesterday and shift.start_time < first_start:
            continue  # started after midnight: Quantum still counts it as yesterday's shift
        payload = {'shift_name': shift.shift_name, 'shift_date': shift.shift_date}
        if PosUserCommand.objects.filter(
            branch__iexact=branch, username__iexact=shift.username, action='close_shift',
            payload=json.dumps(payload),
        ).filter(Q(status='pending') | Q(created_at__gte=recent)).exists():
            continue
        queue_pos_command(branch, 'close_shift', shift.username, payload, MIDNIGHT_SHIFT_CLOSER, replaces=('close_shift', 'open_shift'))
        queued += 1
    return queued


@user_passes_test(is_admin, login_url='/login/')
def pos_users_page(request):
    """Create Quantum POS users, choose their branches, change passwords and manage shifts."""
    response = render(request, 'loraApi/pos_users.html')
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


def pos_branch_names():
    reported = {name.strip() for name in BranchPosReport.objects.values_list('branch', flat=True)}
    names = {name.lower(): name for name in known_branch_names()}
    for name in reported:
        names.setdefault(name.lower(), name)
    hidden = hidden_main_stock_branches()
    return sorted((name for name in names.values() if name.casefold() != 'main' and name.strip().lower() not in hidden), key=str.lower)


@user_passes_test(is_admin, login_url='/login/')
@retry_on_database_lock
def pos_users_api(request):
    expire_pos_commands()
    if request.method == 'GET':
        branch_names = pos_branch_names()
        canonical = {name.lower(): name for name in branch_names}
        reports = {report.branch.strip().lower(): report.reported_at for report in BranchPosReport.objects.all()}
        online_before = timezone.now() - timedelta(seconds=BRANCH_ONLINE_SECONDS)
        online = {name.strip().lower() for name in BranchHeartbeat.objects.filter(last_seen__gt=online_before).values_list('branch', flat=True)}
        now = time.time()
        online |= {key for key, branch in CONNECTED_BRANCHES.items() if now - branch['last_seen'] <= BRANCH_ONLINE_SECONDS}
        keyed = {name.strip().lower() for name in BranchApiKey.objects.values_list('branch', flat=True)}
        branches = [
            {
                'name': name,
                'online': name.lower() in online,
                'has_key': name.lower() in keyed,
                'reported_at': reports[name.lower()].isoformat() if name.lower() in reports else None,
            }
            for name in branch_names
        ]

        users = {}

        def user_entry(username):
            return users.setdefault(username.lower(), {
                'username': username, 'real_name': '', 'is_admin': False, 'is_supervisor': False, 'branches': {},
            })

        # Roles come from the branches where the user can log in. A blocked branch keeps
        # the roles it had, and a role removed later would otherwise still show from there.
        roles = {}
        for row in exclude_hidden_branches(BranchPosUser.objects.all()):
            entry = user_entry(row.username)
            entry['real_name'] = entry['real_name'] or row.real_name
            seen = roles.setdefault(row.username.lower(), {'active': [False, False, False], 'any': [False, False]})
            seen['any'][0] = seen['any'][0] or row.is_admin
            seen['any'][1] = seen['any'][1] or row.is_supervisor
            if row.is_active:
                seen['active'][0] = seen['active'][0] or row.is_admin
                seen['active'][1] = seen['active'][1] or row.is_supervisor
                seen['active'][2] = True
            branch = canonical.get(row.branch.strip().lower(), row.branch.strip())
            entry['branches'][branch] = {
                'state': 'active' if row.is_active else 'blocked',
                'user_branch': row.user_branch,
                'is_all_branches': row.is_all_branches,
            }
        for key, seen in roles.items():
            source = seen['active'] if seen['active'][2] else seen['any']
            users[key]['is_admin'], users[key]['is_supervisor'] = source[0], source[1]

        pending = list(exclude_hidden_branches(PosUserCommand.objects.filter(status='pending')).order_by('created_at'))
        for command in pending:
            if command.action not in ('save_user', 'deactivate_user', 'delete_user'):
                continue
            entry = user_entry(command.username)
            details = json.loads(command.payload or '{}')
            if command.action == 'save_user':
                # The newest save is what the branches are about to get.
                entry['is_admin'] = bool(details.get('is_admin'))
                entry['is_supervisor'] = bool(details.get('is_supervisor'))
            if command.action == 'save_user' and not entry['real_name']:
                entry['real_name'] = details.get('real_name', '')
            branch = canonical.get(command.branch.strip().lower(), command.branch.strip())
            state = entry['branches'].setdefault(branch, {'state': 'absent'})
            state['pending'] = {'save_user': 'allow', 'deactivate_user': 'block', 'delete_user': 'delete'}[command.action]

        shift_cutoff = int((timezone.localdate() - timedelta(days=POS_SHIFT_DAYS - 1)).strftime('%Y%m%d'))
        # The users page can look back at who was logged in where on an older day.
        try:
            logged_date = int(str(request.GET.get('logged_date', '')).replace('-', '') or 0)
        except ValueError:
            logged_date = 0
        shift_filter = Q(shift_date__gte=shift_cutoff)
        if 19000101 <= logged_date < shift_cutoff:
            shift_filter |= Q(shift_date=logged_date)
        shift_rows = list(exclude_hidden_branches(BranchShift.objects.filter(shift_filter)).order_by('-shift_date', '-start_time')[:3000])
        # Admins' shifts are never closed at midnight; mark them, and the shifts Lora closed.
        admin_keys = {
            (row.branch.strip().lower(), row.username.lower())
            for row in BranchPosUser.objects.filter(is_admin=True).only('branch', 'username')
        }
        midnight_closed = set()
        shift_dates = {shift.shift_date for shift in shift_rows}
        for command in PosUserCommand.objects.filter(action='close_shift', created_by=MIDNIGHT_SHIFT_CLOSER, status='completed').only('branch', 'username', 'payload'):
            try:
                details = json.loads(command.payload or '{}')
            except json.JSONDecodeError:
                continue
            if details.get('shift_date') in shift_dates:
                midnight_closed.add((command.branch.strip().lower(), command.username.lower(), details.get('shift_name', ''), details.get('shift_date')))
        shifts = [
            {
                'branch': canonical.get(shift.branch.strip().lower(), shift.branch.strip()),
                'username': shift.username,
                'shift_name': shift.shift_name,
                'shift_date': shift.shift_date,
                'start_time': shift.start_time,
                'end_time': shift.end_time,
                'is_closed': shift.is_closed,
                'is_admin': (shift.branch.strip().lower(), shift.username.lower()) in admin_keys,
                'closed_at_midnight': shift.is_closed and (shift.branch.strip().lower(), shift.username.lower(), shift.shift_name, shift.shift_date) in midnight_closed,
            }
            for shift in shift_rows
        ]
        recent = exclude_hidden_branches(PosUserCommand.objects.all()).order_by('-created_at')[:100]
        return JsonResponse({
            'status': 'ok',
            'branches': branches,
            'users': sorted(users.values(), key=lambda item: item['username'].lower()),
            'shifts': shifts,
            'commands': [pos_command_public_payload(command) for command in recent],
        })

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    action = str(payload.get('action', '')).strip()
    username = str(payload.get('username', '')).strip()
    created_by = request.user.get_username()
    if action != 'cancel' and (not username or len(username) > 100):
        return JsonResponse({'status': 'error', 'message': 'Enter a username (up to 100 characters).'}, status=400)
    password = payload.get('password')
    password = '' if password is None else str(password)
    if password and len(password) < 4:
        return JsonResponse({'status': 'error', 'message': 'The password must be at least 4 characters.'}, status=400)
    known = {name.lower(): name for name in pos_branch_names()}

    def clean_branches(values):
        if not isinstance(values, list):
            return None
        cleaned = []
        for value in values:
            name = known.get(str(value).strip().lower())
            if name is None:
                return None
            if name not in cleaned:
                cleaned.append(name)
        return cleaned

    if action == 'save_user':
        allowed = clean_branches(payload.get('branches'))
        if allowed is None:
            return JsonResponse({'status': 'error', 'message': 'Choose branches from the list.'}, status=400)
        real_name = str(payload.get('real_name', '')).strip()[:255]
        details = {
            'real_name': real_name,
            'is_admin': bool(payload.get('is_admin')),
            'is_supervisor': bool(payload.get('is_supervisor')),
        }
        existing = {
            row.branch.strip().lower(): row
            for row in BranchPosUser.objects.filter(username__iexact=username)
        }
        needs_password = [name for name in allowed if name.lower() not in existing]
        if needs_password and not password:
            return JsonResponse({
                'status': 'error',
                'message': f'Enter a password: the user does not exist yet in {", ".join(needs_password)}.',
                'needs_password': needs_password,
            }, status=400)
        queued = []
        with transaction.atomic():
            for name in allowed:
                command_payload = dict(details)
                if password:
                    command_payload['password'] = password
                queue_pos_command(name, 'save_user', username, command_payload, created_by, replaces=('deactivate_user', 'set_password', 'delete_user'))
                queued.append(name)
            blocked = []
            for name in known.values():
                if name in allowed:
                    continue
                row = existing.get(name.lower())
                has_pending_allow = PosUserCommand.objects.filter(branch__iexact=name, username__iexact=username, status='pending', action='save_user').exists()
                if (row and row.is_active) or has_pending_allow:
                    queue_pos_command(name, 'deactivate_user', username, {}, created_by, replaces=('save_user', 'set_password', 'delete_user'))
                    blocked.append(name)
        return JsonResponse({'status': 'ok', 'allowed': queued, 'blocked': blocked})

    if action == 'set_password':
        branches = clean_branches(payload.get('branches'))
        if not branches:
            return JsonResponse({'status': 'error', 'message': 'Choose at least one branch.'}, status=400)
        if not password:
            return JsonResponse({'status': 'error', 'message': 'Enter the new password.'}, status=400)
        with transaction.atomic():
            for name in branches:
                queue_pos_command(name, 'set_password', username, {'password': password}, created_by)
        return JsonResponse({'status': 'ok', 'branches': branches})

    if action == 'delete_user':
        branches = clean_branches(payload.get('branches'))
        if not branches:
            return JsonResponse({'status': 'error', 'message': 'Choose at least one branch to delete the user from.'}, status=400)
        with transaction.atomic():
            for name in branches:
                queue_pos_command(
                    name, 'delete_user', username, {}, created_by,
                    replaces=('save_user', 'deactivate_user', 'set_password'),
                )
        return JsonResponse({'status': 'ok', 'branches': branches})

    if action in ('close_shift', 'open_shift'):
        branch = known.get(str(payload.get('branch', '')).strip().lower())
        shift_name = str(payload.get('shift_name', '')).strip()
        try:
            shift_date = int(payload.get('shift_date'))
            datetime.strptime(str(shift_date), '%Y%m%d')
        except (TypeError, ValueError):
            return JsonResponse({'status': 'error', 'message': 'A valid shift date is required.'}, status=400)
        if not branch:
            return JsonResponse({'status': 'error', 'message': 'Choose a branch.'}, status=400)
        command = queue_pos_command(
            branch, action, username, {'shift_name': shift_name, 'shift_date': shift_date}, created_by,
            replaces=('close_shift', 'open_shift'),
        )
        return JsonResponse({'status': 'ok', 'command': pos_command_public_payload(command)})

    if action == 'cancel':
        command = PosUserCommand.objects.filter(command_id=str(payload.get('command_id', '')), status='pending').first()
        if command is None:
            return JsonResponse({'status': 'error', 'message': 'That change is no longer waiting.'}, status=404)
        wipe_pos_command_password(command)
        command.status = 'cancelled'
        command.error = f'Cancelled by {created_by}.'
        command.completed_at = timezone.now()
        command.save(update_fields=['payload', 'status', 'error', 'completed_at'])
        return JsonResponse({'status': 'ok'})

    return JsonResponse({'status': 'error', 'message': 'Unknown action.'}, status=400)


@csrf_exempt
def branch_pos_user_commands(request):
    """Pending POS user and shift changes for one branch (the only place a password is sent)."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    branch = str(request.GET.get('branch', '')).strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    expire_pos_commands()
    # Shifts are no longer closed at midnight: drop any midnight close still waiting.
    PosUserCommand.objects.filter(
        branch__iexact=branch, status='pending', action='close_shift', created_by=MIDNIGHT_SHIFT_CLOSER,
    ).update(status='cancelled', error='Midnight close turned off.', completed_at=timezone.now())
    commands = []
    for command in PosUserCommand.objects.filter(branch__iexact=branch, status='pending').order_by('created_at')[:50]:
        try:
            details = json.loads(command.payload or '{}')
        except json.JSONDecodeError:
            details = {}
        commands.append({
            'id': command.command_id,
            'action': command.action,
            'username': command.username,
            'real_name': details.get('real_name', ''),
            'is_admin': bool(details.get('is_admin')),
            'is_supervisor': bool(details.get('is_supervisor')),
            'password': details.get('password') or '',
            'shift_name': details.get('shift_name', ''),
            'shift_date': details.get('shift_date') or 0,
            'requested_by': command.created_by,
        })
    response = JsonResponse({'status': 'ok', 'commands': commands})
    response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
def complete_branch_pos_user_command(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    command = PosUserCommand.objects.filter(command_id=str(payload.get('id', '')), branch__iexact=branch).first()
    if command is None:
        return JsonResponse({'status': 'error', 'message': 'Command not found for this branch.'}, status=404)
    if command.status == 'pending':
        wipe_pos_command_password(command)
        command.status = 'completed' if payload.get('success') else 'failed'
        command.error = str(payload.get('error', ''))[:2000]
        command.completed_at = timezone.now()
        command.save(update_fields=['payload', 'status', 'error', 'completed_at'])
    return JsonResponse({'status': 'ok', 'command_status': command.status})


@csrf_exempt
@retry_on_database_lock
def report_branch_pos_users(request):
    """A branch reports its Quantum users (no passwords) and recent shifts."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    users = payload.get('users')
    shifts = payload.get('shifts')
    if not branch or not isinstance(users, list) or not isinstance(shifts, list):
        return JsonResponse({'status': 'error', 'message': 'Branch, users and shifts lists are required.'}, status=400)
    denied = branch_key_error(request, branch)
    if denied:
        return denied

    user_rows = {}
    for item in users:
        if not isinstance(item, dict):
            continue
        username = str(item.get('username', '')).strip()[:100]
        if not username:
            continue
        user_rows[username.lower()] = BranchPosUser(
            branch=branch,
            username=username,
            real_name=str(item.get('real_name', '') or '').strip()[:255],
            is_active=bool(item.get('is_active')),
            is_admin=bool(item.get('is_admin')),
            is_supervisor=bool(item.get('is_supervisor')),
            user_branch=str(item.get('user_branch', '') or '').strip()[:255],
            is_all_branches=bool(item.get('is_all_branches')),
        )
    shift_rows = []
    for item in shifts[:2000]:
        if not isinstance(item, dict):
            continue
        try:
            shift_rows.append(BranchShift(
                branch=branch,
                username=str(item.get('username', '')).strip()[:100],
                shift_name=str(item.get('shift_name', '') or '').strip()[:100],
                shift_date=int(item.get('shift_date')),
                start_time=int(item.get('start_time') or 0),
                end_time=int(item.get('end_time') or 0),
                is_closed=bool(item.get('is_closed')),
            ))
        except (TypeError, ValueError):
            continue
    with transaction.atomic():
        BranchPosUser.objects.filter(branch__iexact=branch).delete()
        BranchPosUser.objects.bulk_create(user_rows.values(), batch_size=500)
        # A branch sends its last week of shifts: replace only that week, so older
        # days stay and the users page can look back at who was logged in where.
        window_start = int((timezone.localdate() - timedelta(days=POS_SHIFT_DAYS - 1)).strftime('%Y%m%d'))
        if shift_rows:
            window_start = min(window_start, min(row.shift_date for row in shift_rows))
        history_start = int((timezone.localdate() - timedelta(days=POS_SHIFT_HISTORY_DAYS)).strftime('%Y%m%d'))
        BranchShift.objects.filter(branch__iexact=branch).filter(Q(shift_date__gte=window_start) | Q(shift_date__lt=history_start)).delete()
        BranchShift.objects.bulk_create(shift_rows, batch_size=500)
        report = BranchPosReport.objects.filter(branch__iexact=branch).first() or BranchPosReport(branch=branch)
        report.save()
    return JsonResponse({'status': 'ok', 'users': len(user_rows), 'shifts': len(shift_rows)})


# ---------------------------------------------------------------------------
# Sales reports: each branch POS sends its end-of-day report figures per day; the website keeps
# them, shows the report for any day (all users or one user) and can send it to any branch printer.
# The text is built the same way as the end-of-day report the POS prints.
# ---------------------------------------------------------------------------

def sales_shop_today():
    try:
        zone = ZoneInfo(getattr(settings, 'WHATSAPP_STOCK_TIME_ZONE', '') or 'Africa/Harare')
    except ZoneInfoNotFoundError:
        zone = timezone.get_current_timezone()
    return timezone.now().astimezone(zone).date()


def report_money(value):
    return f"{Decimal(str(value or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"


def report_paid(paid, usd, currency):
    # "990.98", "32.59 (base USD 31.04)" for USD with a surcharge, "1,067.50 ZIG (USD 30.50)".
    if currency == 'USD':
        return report_money(paid) if report_money(paid) == report_money(usd) else f'{report_money(paid)} (base USD {report_money(usd)})'
    return f'{report_money(paid)} {currency} (USD {report_money(usd)})'


def sales_day_cashiers(day, cashier=''):
    rows = sorted(day.cashiers or [], key=lambda item: str(item.get('cashier', '')))
    if cashier:
        rows = [item for item in rows if str(item.get('cashier', '')).strip().casefold() == cashier.strip().casefold()]
    return rows


def build_sales_report_lines(day, cashier=''):
    """The report as lines of (text, style, indent), as the POS prints its end-of-day report."""
    D = lambda value: Decimal(str(value or 0))
    cashiers = sales_day_cashiers(day, cashier)
    title = 'USER SALES REPORT' if cashier else 'END-OF-DAY SALES REPORT'
    lines = [
        {'text': title, 'style': 'title', 'indent': 0},
        {'text': f'Branch: {day.branch}', 'style': 'body', 'indent': 0},
        {'text': f'Date: {day.sale_date.isoformat()}', 'style': 'body', 'indent': 0},
    ]
    if cashier:
        lines.append({'text': f'User: {cashiers[0]["cashier"] if cashiers else cashier}', 'style': 'body', 'indent': 0})
    lines += [{'text': '', 'style': 'rule', 'indent': 0}, {'text': 'CASHIER PAYMENT TOTALS', 'style': 'bold', 'indent': 0}]
    methods = {}
    total_returns = Decimal('0')
    for item in cashiers:
        lines.append({'text': str(item.get('cashier', 'Unknown')), 'style': 'bold', 'indent': 0})
        lines.append({'text': f'Receipts: {int(item.get("receipts") or 0)}', 'style': 'body', 'indent': 10})
        user_usd = Decimal('0')
        for method in sorted(item.get('methods') or [], key=lambda entry: str(entry.get('method', ''))):
            name = str(method.get('method', 'Unknown'))
            currency = str(method.get('currency') or 'USD')
            lines.append({'text': f'{name}: {report_paid(D(method.get("paid")), D(method.get("usd")), currency)}', 'style': 'body', 'indent': 10})
            user_usd += D(method.get('usd'))
            total = methods.setdefault(name, {'currency': currency, 'paid': Decimal('0'), 'usd': Decimal('0'), 'tax_paid': Decimal('0'), 'tax_usd': Decimal('0')})
            for key in ('paid', 'usd', 'tax_paid', 'tax_usd'):
                total[key] += D(method.get(key))
        returns = D(item.get('returns_usd'))
        total_returns += returns
        if returns != 0:
            lines.append({'text': f'Returns (already taken off): USD {report_money(returns)}', 'style': 'body', 'indent': 10})
        lines.append({'text': f'User total: USD {report_money(user_usd)}', 'style': 'bold', 'indent': 10})

    lines += [{'text': '', 'style': 'rule', 'indent': 0}, {'text': 'USER TOTALS BY PAYMENT METHOD' if cashier else 'ALL USERS BY PAYMENT METHOD', 'style': 'bold', 'indent': 0}]
    for name in sorted(methods):
        total = methods[name]
        lines.append({'text': f'{name}: {report_paid(total["paid"], total["usd"], total["currency"])}', 'style': 'body', 'indent': 0})
        lines.append({'text': f'Tax: {report_paid(total["tax_paid"], total["tax_usd"], total["currency"])}', 'style': 'body', 'indent': 10})
    all_usd = sum((total['usd'] for total in methods.values()), Decimal('0'))
    lines.append({'text': f'{"User" if cashier else "All users"} total: USD {report_money(all_usd)}', 'style': 'bold', 'indent': 0})
    lines.append({'text': f'Total tax: USD {report_money(sum((total["tax_usd"] for total in methods.values()), Decimal("0")))}', 'style': 'bold', 'indent': 0})
    if total_returns != 0:
        lines.append({'text': f'Returns (already taken off): USD {report_money(total_returns)}', 'style': 'bold', 'indent': 0})
    receipts = sum(int(item.get('receipts') or 0) for item in cashiers) if cashier else int(day.receipts or 0)
    lines.append({'text': f'Total receipts: {receipts}', 'style': 'bold', 'indent': 0})
    cancelled = sorted(day.cancelled or [], key=lambda item: str(item.get('invoice', '')))
    if cashier:
        cancelled = [item for item in cancelled if str(item.get('cashier', '')).strip().casefold() == cashier.strip().casefold()]
    if cancelled:
        lines += [{'text': '', 'style': 'rule', 'indent': 0}, {'text': f'CANCELLED INVOICES: {len(cancelled)}', 'style': 'bold', 'indent': 0}]
        for item in cancelled:
            part = ' (part)' if item.get('part') else ''
            lines.append({'text': f'{item.get("invoice", "")}{part}  {item.get("cashier", "")}  {report_money(D(item.get("paid")))} {item.get("currency", "")}', 'style': 'body', 'indent': 0})
    lines.append({'text': '', 'style': 'rule', 'indent': 0})
    return {'title': title, 'lines': lines, 'total_usd': report_money(all_usd), 'receipts': receipts, 'users': len(cashiers)}


@csrf_exempt
@retry_on_database_lock
def publish_sales_day(request):
    """A branch POS sends one day's end-of-day report figures; they replace what it sent before."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)

    def number(value):
        value = Decimal(str(value if value is not None else 0))
        if not value.is_finite() or abs(value) >= Decimal('1e15'):
            raise ValueError
        return value.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)

    try:
        payload = json.loads(request.body or '{}')
        branch = str(payload.get('branch') or '').strip()
        sale_date = parse_date(str(payload.get('sale_date') or ''))
        if not branch or len(branch) > 255 or sale_date is None or sale_date.year < 2000:
            raise ValueError
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Branch and sale date are required.'}, status=400)
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    try:
        receipts = int(payload.get('receipts') or 0)
        if not 0 <= receipts < 2**31:
            raise ValueError
        cashiers = []
        total_usd = Decimal('0')
        for item in payload.get('cashiers') or []:
            methods = []
            for method in item.get('methods') or []:
                entry = {
                    'method': str(method.get('method') or 'Unknown')[:100],
                    'currency': str(method.get('currency') or 'USD')[:20],
                }
                for key in ('paid', 'usd', 'tax_paid', 'tax_usd'):
                    entry[key] = str(number(method.get(key)))
                total_usd += Decimal(entry['usd'])
                methods.append(entry)
            user_receipts = int(item.get('receipts') or 0)
            if not 0 <= user_receipts < 2**31:
                raise ValueError
            cashiers.append({
                'cashier': str(item.get('cashier') or '').strip()[:150] or 'Unknown',
                'receipts': user_receipts,
                'returns_usd': str(number(item.get('returns_usd'))),
                'methods': methods,
            })
        cancelled = [
            {
                'invoice': str(item.get('invoice') or '')[:100],
                'part': bool(item.get('part')),
                'cashier': str(item.get('cashier') or '')[:150],
                'paid': str(number(item.get('paid'))),
                'currency': str(item.get('currency') or '')[:20],
            }
            for item in (payload.get('cancelled') or [])[:2000]
        ]
        if len(cashiers) > 1000:
            raise ValueError
        # Receipt lines (POSViewer 1.58 and later). Older versions leave them out: keep what is there.
        lines = None
        if isinstance(payload.get('lines'), list):
            if len(payload['lines']) > SALE_LINES_PER_DAY_LIMIT:
                raise ValueError
            lines = []
            for item in payload['lines']:
                product_id = int(item.get('product_id') or 0)
                if not -2**31 <= product_id < 2**31:
                    raise ValueError
                lines.append(BranchSaleLine(
                    branch=branch,
                    sale_date=sale_date,
                    invoice=str(item.get('invoice') or '').strip()[:100] or '?',
                    cashier=str(item.get('cashier') or '').strip()[:150] or 'Unknown',
                    sale_time=str(item.get('time') or '').strip()[:20],
                    product_id=product_id,
                    product_name=str(item.get('product_name') or '').strip()[:255],
                    quantity=number(item.get('quantity')).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP),
                    total_usd=number(item.get('total_usd')),
                    returned=bool(item.get('returned')),
                ))
    except (AttributeError, TypeError, ValueError, InvalidOperation):
        return JsonResponse({'status': 'error', 'message': 'The sales figures are not valid.'}, status=400)

    day = BranchSalesDay.objects.filter(branch__iexact=branch, sale_date=sale_date).first() or BranchSalesDay(branch=branch, sale_date=sale_date)
    day.branch = branch
    day.receipts = receipts
    day.total_usd = total_usd
    day.cashiers = cashiers
    day.cancelled = cancelled
    day.updated_at = timezone.now()
    with transaction.atomic():
        day.save()
        if lines is not None:
            BranchSaleLine.objects.filter(branch__iexact=branch, sale_date=sale_date).delete()
            BranchSaleLine.objects.bulk_create(lines, batch_size=1000)
    return JsonResponse({'status': 'ok', 'branch': branch, 'sale_date': sale_date.isoformat(), 'users': len(cashiers)})


SALE_LINES_PER_DAY_LIMIT = 50000


@login_required(login_url='/login/')
def sales_reports_page(request):
    response = render(request, 'loraApi/sales_reports.html', {'today': sales_shop_today().isoformat()})
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


def sales_print_job_payload(job):
    return {
        'id': job.job_id, 'print_branch': job.print_branch, 'report_branch': job.report_branch,
        'report_date': job.report_date.isoformat(), 'cashier': job.cashier, 'title': job.title,
        'status': job.status, 'error': job.error, 'requested_by': job.requested_by,
        'requested_at': job.requested_at.isoformat() if job.requested_at else None,
        'completed_at': job.completed_at.isoformat() if job.completed_at else None,
    }


def sales_report_branches(raw):
    if isinstance(raw, list):
        values = raw
    else:
        values = str(raw or '').split(',')
    return [str(value).strip() for value in values if str(value).strip()]


@login_required(login_url='/login/')
@csrf_exempt
@retry_on_database_lock
def sales_reports_api(request):
    if request.method == 'GET':
        day_value = str(request.GET.get('date', '')).strip()
        report_date = parse_date(day_value) if day_value else sales_shop_today()
        if report_date is None:
            return JsonResponse({'status': 'error', 'message': 'Choose a valid date.'}, status=400)
        cashier = str(request.GET.get('user', '')).strip()
        wanted = {name.casefold() for name in sales_report_branches(request.GET.get('branches'))}
        days = list(exclude_hidden_branches(BranchSalesDay.objects.filter(sale_date=report_date)).order_by('branch'))
        keyed = {item.branch.casefold() for item in BranchApiKey.objects.all()}
        hidden = hidden_main_stock_branches()
        branch_names = sorted(
            {name for name in {*known_branch_names(), *(day.branch for day in days)} if name.strip().lower() not in hidden},
            key=str.casefold,
        )
        online_since = timezone.now() - timedelta(seconds=BRANCH_ONLINE_SECONDS)
        online = {name.strip().casefold() for name in BranchHeartbeat.objects.filter(last_seen__gte=online_since).values_list('branch', flat=True)}
        by_branch = {day.branch.casefold(): day for day in days}
        reports = []
        users = set()
        for day in days:
            users.update(str(item.get('cashier', '')) for item in day.cashiers or [])
            if wanted and day.branch.casefold() not in wanted:
                continue
            if cashier and not sales_day_cashiers(day, cashier):
                continue
            built = build_sales_report_lines(day, cashier)
            reports.append({'branch': day.branch, 'updated_at': day.updated_at.isoformat(), **built})
        user_totals = []
        for day in days:
            for item in day.cashiers or []:
                methods = item.get('methods') or []
                usd = sum((Decimal(str(method.get('usd') or 0)) for method in methods), Decimal('0'))
                user_totals.append({
                    'branch': day.branch,
                    'user': str(item.get('cashier', '')),
                    'total_usd': report_money(usd),
                    'total': float(usd),
                    'receipts': int(item.get('receipts') or 0),
                    'returns_usd': report_money(item.get('returns_usd')),
                    'methods': [
                        {'method': str(method.get('method', '')), 'amount': report_paid(Decimal(str(method.get('paid') or 0)), Decimal(str(method.get('usd') or 0)), str(method.get('currency') or 'USD'))}
                        for method in sorted(methods, key=lambda entry: str(entry.get('method', '')))
                    ],
                })
        user_totals.sort(key=lambda item: (-item['total'], item['branch'].casefold(), item['user'].casefold()))
        recent_dates = list(
            BranchSalesDay.objects.order_by('-sale_date').values_list('sale_date', flat=True).distinct()[:45]
        )
        response = JsonResponse({
            'status': 'ok',
            'date': report_date.isoformat(),
            'today': sales_shop_today().isoformat(),
            'user': cashier,
            'branches': [
                {
                    'name': name,
                    'has_data': name.casefold() in by_branch,
                    'total_usd': report_money(by_branch[name.casefold()].total_usd) if name.casefold() in by_branch else None,
                    'receipts': by_branch[name.casefold()].receipts if name.casefold() in by_branch else 0,
                    'updated_at': by_branch[name.casefold()].updated_at.isoformat() if name.casefold() in by_branch else None,
                    'can_print': name.casefold() in keyed,
                    'online': name.strip().casefold() in online,
                    'users': len(by_branch[name.casefold()].cashiers or []) if name.casefold() in by_branch else 0,
                }
                for name in branch_names
            ],
            'users': sorted((user for user in users if user), key=str.casefold),
            'reports': reports,
            'user_totals': user_totals,
            'recent_dates': [value.isoformat() for value in recent_dates],
            'jobs': [sales_print_job_payload(job) for job in SalesReportPrint.objects.all()[:15]],
        })
        response['Cache-Control'] = 'no-store'
        return response

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    action = str(payload.get('action') or 'print')
    if action == 'cancel':
        job = SalesReportPrint.objects.filter(job_id=str(payload.get('id', ''))).first()
        if job is None:
            return JsonResponse({'status': 'error', 'message': 'Print not found.'}, status=404)
        if job.status == 'pending':
            job.status = 'cancelled'
            job.completed_at = timezone.now()
            job.save(update_fields=['status', 'completed_at'])
        return JsonResponse({'status': 'ok', 'job': sales_print_job_payload(job)})

    report_date = parse_date(str(payload.get('date', '')).strip())
    cashier = str(payload.get('user', '')).strip()
    print_branch = {name.casefold(): name for name in known_branch_names()}.get(str(payload.get('print_branch', '')).strip().casefold())
    if report_date is None:
        return JsonResponse({'status': 'error', 'message': 'Choose a valid date.'}, status=400)
    if not print_branch:
        return JsonResponse({'status': 'error', 'message': 'Choose the branch whose printer should print the report.'}, status=400)
    if not BranchApiKey.objects.filter(branch__iexact=print_branch).exists():
        return JsonResponse({'status': 'error', 'message': f'{print_branch} has no branch key yet, so its POS cannot receive prints. Create one on the Settings page.'}, status=400)
    wanted = {name.casefold() for name in sales_report_branches(payload.get('branches'))}
    days = [day for day in BranchSalesDay.objects.filter(sale_date=report_date).order_by('branch') if not wanted or day.branch.casefold() in wanted]
    if cashier:
        days = [day for day in days if sales_day_cashiers(day, cashier)]
    if not days:
        return JsonResponse({'status': 'error', 'message': 'There is no saved report for that day and choice.'}, status=400)
    jobs = []
    for day in days:
        built = build_sales_report_lines(day, cashier)
        jobs.append(SalesReportPrint.objects.create(
            job_id=uuid.uuid4().hex,
            print_branch=print_branch,
            report_branch=day.branch,
            report_date=report_date,
            cashier=cashier,
            title=f'{built["title"].title()} · {day.branch} · {report_date.isoformat()}{f" · {cashier}" if cashier else ""}',
            lines=built['lines'],
            requested_by=request.user.get_username(),
        ))
    return JsonResponse({
        'status': 'accepted',
        'message': f'{len(jobs)} report{"s" if len(jobs) != 1 else ""} sent to the {print_branch} printer. It prints on the POS\'s next sync.',
        'jobs': [sales_print_job_payload(job) for job in jobs],
    }, status=202)


@csrf_exempt
@retry_on_database_lock
def branch_sales_report_prints(request):
    """Reports waiting for this branch's printer. Each one is handed out once."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    branch = str(request.GET.get('branch', '')).strip()
    if not branch:
        return JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    now = timezone.now()
    jobs = []
    with transaction.atomic():
        for job in SalesReportPrint.objects.select_for_update().filter(print_branch__iexact=branch, status='pending').order_by('requested_at')[:10]:
            job.status = 'sent'
            job.sent_at = now
            job.save(update_fields=['status', 'sent_at'])
            jobs.append({'id': job.job_id, 'title': job.title, 'requested_by': job.requested_by, 'lines': job.lines})
    response = JsonResponse({'status': 'ok', 'jobs': jobs})
    response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
def complete_branch_sales_report_print(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'}, status=400)
    branch = str(payload.get('branch', '')).strip()
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    job = SalesReportPrint.objects.filter(job_id=str(payload.get('id', '')), print_branch__iexact=branch).first()
    if job is None:
        return JsonResponse({'status': 'error', 'message': 'Print not found for this branch.'}, status=404)
    if job.status in ('pending', 'sent'):
        job.status = 'printed' if payload.get('success') else 'failed'
        job.error = str(payload.get('error', ''))[:2000]
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'error', 'completed_at'])
    return JsonResponse({'status': 'ok', 'job_status': job.status})


# --------------------------------------------------------------------------
# Products sold: every receipt line, by cashier and by product.
# --------------------------------------------------------------------------

PRODUCT_SALES_MAX_DAYS = 93
PRODUCT_SALES_MAX_RECEIPTS = 1500


@login_required(login_url='/login/')
def product_sales_page(request):
    response = render(request, 'loraApi/product_sales.html', {'today': sales_shop_today().isoformat()})
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


@login_required(login_url='/login/')
def product_sales_api(request):
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    hidden = hidden_main_stock_branches()
    names = {}
    for name in list(BranchSalesDay.objects.values_list('branch', flat=True).distinct()) + list(BranchSaleLine.objects.values_list('branch', flat=True).distinct()):
        clean = name.strip()
        if clean and clean.lower() not in hidden and clean.lower() != 'main':
            names.setdefault(clean.casefold(), clean)
    with_lines = {name.strip().casefold() for name in BranchSaleLine.objects.values_list('branch', flat=True).distinct()}
    branches = [{'branch': name, 'has_lines': key in with_lines} for key, name in sorted(names.items())]

    today = sales_shop_today()
    start = parse_date(str(request.GET.get('from', '')).strip()) or today
    end = parse_date(str(request.GET.get('to', '')).strip()) or start
    if end < start:
        start, end = end, start
    if (end - start).days >= PRODUCT_SALES_MAX_DAYS:
        return JsonResponse({'status': 'error', 'message': f'Choose at most {PRODUCT_SALES_MAX_DAYS} days.'}, status=400)
    result = {'status': 'ok', 'branches': branches, 'from': start.isoformat(), 'to': end.isoformat(),
              'people': [], 'receipts': [], 'products': [], 'cashiers': [], 'truncated': False}

    branch = str(request.GET.get('branch', '')).strip()
    if not branch:
        return JsonResponse(result)
    if branch.lower() in hidden:
        return JsonResponse({'status': 'error', 'message': 'That branch is hidden on the Settings page.'}, status=404)
    rows = BranchSaleLine.objects.filter(branch__iexact=branch, sale_date__gte=start, sale_date__lte=end)
    result['cashiers'] = sorted({name for name in rows.values_list('cashier', flat=True).distinct()}, key=str.casefold)
    cashier = str(request.GET.get('cashier', '')).strip()
    if cashier:
        rows = rows.filter(cashier__iexact=cashier)
    query = str(request.GET.get('q', '')).strip()[:100]

    receipts = {}
    products = {}
    people = {}
    for line in rows.order_by('-sale_date', '-sale_time', '-invoice', 'id').iterator(chunk_size=2000):
        sign = Decimal('-1') if line.returned else Decimal('1')
        key = (line.sale_date, line.invoice)
        receipt = receipts.get(key)
        if receipt is None:
            receipt = receipts[key] = {
                'invoice': line.invoice, 'date': line.sale_date.isoformat(), 'time': line.sale_time,
                'cashier': line.cashier, 'total_usd': Decimal('0'), 'items': Decimal('0'),
                'returned': False, 'lines': [], 'match': not query,
            }
        name = line.product_name or f'Product {line.product_id}'
        matches = bool(query) and (query.casefold() in name.casefold() or query == str(line.product_id))
        receipt['match'] = receipt['match'] or matches
        receipt['returned'] = receipt['returned'] or line.returned
        receipt['total_usd'] += line.total_usd * sign
        if not line.returned:
            receipt['items'] += line.quantity
        receipt['lines'].append({
            'product_id': line.product_id, 'name': name, 'quantity': str(line.quantity.normalize()),
            'total_usd': str((line.total_usd * sign).quantize(Decimal('0.01'))), 'returned': line.returned, 'match': matches,
        })

        person = people.setdefault(line.cashier.casefold(), {'cashier': line.cashier, 'receipts': set(), 'items': Decimal('0'), 'total_usd': Decimal('0'), 'returns_usd': Decimal('0')})
        person['receipts'].add(key)
        if line.returned:
            person['returns_usd'] += line.total_usd
        else:
            person['items'] += line.quantity
        person['total_usd'] += line.total_usd * sign

        if not query or matches:
            product = products.setdefault(line.product_id, {'product_id': line.product_id, 'name': name, 'quantity': Decimal('0'), 'total_usd': Decimal('0'), 'receipts': {}})
            if line.returned:
                product['quantity'] -= line.quantity
            else:
                product['quantity'] += line.quantity
            product['total_usd'] += line.total_usd * sign
            sold = product['receipts'].setdefault(key, {'invoice': line.invoice, 'date': line.sale_date.isoformat(), 'time': line.sale_time, 'cashier': line.cashier, 'quantity': Decimal('0'), 'returned': False})
            sold['quantity'] += line.quantity if not line.returned else 0
            sold['returned'] = sold['returned'] or line.returned

    money = lambda value: str(value.quantize(Decimal('0.01')))
    qty = lambda value: str(value.normalize()) if value else '0'
    shown = [receipt for receipt in receipts.values() if receipt['match']]
    result['truncated'] = len(shown) > PRODUCT_SALES_MAX_RECEIPTS
    result['receipts'] = [
        {**receipt, 'total_usd': money(receipt['total_usd']), 'items': qty(receipt['items'])}
        for receipt in shown[:PRODUCT_SALES_MAX_RECEIPTS]
    ]
    result['people'] = sorted((
        {'cashier': p['cashier'], 'receipts': len(p['receipts']), 'items': qty(p['items']), 'total_usd': money(p['total_usd']), 'returns_usd': money(p['returns_usd'])}
        for p in people.values()
    ), key=lambda p: -Decimal(p['total_usd']))
    result['products'] = sorted((
        {'product_id': p['product_id'], 'name': p['name'], 'quantity': qty(p['quantity']), 'total_usd': money(p['total_usd']),
         'receipt_count': len(p['receipts']),
         'receipts': [{**r, 'quantity': qty(r['quantity'])} for r in list(p['receipts'].values())[:300]]}
        for p in products.values()
    ), key=lambda p: (-Decimal(p['quantity']), p['name'].casefold()))[:500]
    result['receipt_count'] = len(shown)
    return JsonResponse(result)


# --------------------------------------------------------------------------
# App updates: upload an installer here, then update branches one by one.
# POSViewer updates itself, and also installs Lora Fiscalisation updates (?app=fiscal).
# --------------------------------------------------------------------------

POSVIEWER_UPLOAD_CHUNK = 512 * 1024  # stays under nginx's default 1 MB request limit
POSVIEWER_MAX_INSTALLER = 300 * 1024 * 1024
POSVIEWER_UPDATE_STATUSES = ('requested', 'downloading', 'installing', 'done', 'failed')
UPDATE_APPS = {
    'posviewer': {'name': 'POSViewer', 'installer': 'LoraPOSReturns-Setup-{}.exe', 'example': '1.59'},
    'fiscal': {'name': 'Lora Fiscalisation', 'installer': 'LoraPOS-Setup-{}-x64.exe', 'example': '1.0.13'},
}


def update_app(request):
    """Which app a request is about. Branches from before Lora Fiscalisation updates send none."""
    return request.GET.get('app') or 'posviewer'


def unknown_update_app():
    return JsonResponse({'status': 'error', 'message': 'Unknown app.'}, status=400)


def posviewer_updates_dir():
    folder = Path(os.environ.get('LORA_POSVIEWER_UPDATES_DIR') or (Path(settings.BASE_DIR).parent / 'posviewer-updates'))
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def posviewer_version_key(value):
    parts = []
    for piece in str(value or '').strip().split('.'):
        if not piece.isdigit():
            return ()
        parts.append(int(piece))
    return tuple(parts)


def posviewer_installer_path(release):
    return posviewer_updates_dir() / UPDATE_APPS[release.app]['installer'].format(release.version)


def latest_posviewer_release(app='posviewer'):
    releases = [release for release in PosViewerRelease.objects.filter(app=app, is_complete=True) if posviewer_version_key(release.version)]
    return max(releases, key=lambda release: posviewer_version_key(release.version), default=None)


def posviewer_release_payload(release):
    return None if release is None else {
        'version': release.version, 'size': release.size, 'sha256': release.sha256,
        'uploaded_by': release.uploaded_by, 'uploaded_at': release.uploaded_at.isoformat(),
    }


@login_required(login_url='/login/')
@csrf_exempt
def posviewer_updates_api(request):
    """Settings page: the latest installer, each branch's version and update progress."""
    app = update_app(request)
    if app not in UPDATE_APPS:
        return unknown_update_app()
    if request.method == 'GET':
        latest = latest_posviewer_release(app)
        hidden = hidden_main_stock_branches()
        states = {row.branch.casefold(): row for row in PosViewerBranchUpdate.objects.filter(app=app)}
        branches = []
        for name in sorted({name for name in known_branch_names() if name.strip().lower() not in hidden}, key=str.casefold):
            row = states.get(name.casefold())
            branches.append({
                'branch': name,
                'app_version': row.app_version if row else '',
                'checked_at': row.checked_at.isoformat() if row and row.checked_at else None,
                'update_to': row.update_to if row else '',
                'status': row.status if row else '',
                'progress': row.progress if row else 0,
                'message': row.message if row else '',
                'status_at': row.status_at.isoformat() if row and row.status_at else None,
                'requested_by': row.requested_by if row else '',
                'up_to_date': bool(row and latest and posviewer_version_key(row.app_version) >= posviewer_version_key(latest.version)),
            })
        return JsonResponse({'status': 'ok', 'latest': posviewer_release_payload(latest), 'branches': branches,
                             'chunk_size': POSVIEWER_UPLOAD_CHUNK})

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)
    if not request.user.is_superuser:
        return JsonResponse({'status': 'error', 'message': 'Only an administrator can update branches.'}, status=403)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON.'}, status=400)
    action = payload.get('action')
    branch = str(payload.get('branch') or '').strip()
    if action not in ('update', 'cancel') or not branch:
        return JsonResponse({'status': 'error', 'message': 'Choose a branch and update or cancel.'}, status=400)
    known = {name.casefold(): name for name in known_branch_names()}
    if branch.casefold() not in known:
        return JsonResponse({'status': 'error', 'message': 'Unknown branch.'}, status=404)
    branch = known[branch.casefold()]
    row = PosViewerBranchUpdate.objects.filter(app=app, branch__iexact=branch).first() or PosViewerBranchUpdate(app=app, branch=branch)
    if action == 'cancel':
        if row.status in ('downloading', 'installing'):
            return JsonResponse({'status': 'error', 'message': 'The branch is already installing it.'}, status=409)
        row.update_to, row.status, row.message, row.status_at = '', '', 'Cancelled on the website.', timezone.now()
        row.save()
        return JsonResponse({'status': 'ok'})
    latest = latest_posviewer_release(app)
    if latest is None:
        return JsonResponse({'status': 'error', 'message': 'Upload an installer first.'}, status=400)
    if app == 'fiscal' and not row.app_version:
        return JsonResponse({'status': 'error', 'message': f'Lora Fiscalisation was not found at {branch}. It needs POSViewer 1.61 or newer on the same PC and Windows user.'}, status=409)
    if row.app_version and posviewer_version_key(row.app_version) >= posviewer_version_key(latest.version):
        return JsonResponse({'status': 'error', 'message': f'{branch} already runs {row.app_version}.'}, status=409)
    row.update_to = latest.version
    row.requested_by = request.user.get_username()[:150]
    row.requested_at = row.status_at = timezone.now()
    row.status = 'requested'
    row.progress = 0
    row.message = 'Waiting for the branch to collect it (within a minute while POSViewer runs).'
    row.save()
    return JsonResponse({'status': 'ok', 'version': latest.version})


@login_required(login_url='/login/')
@csrf_exempt
def posviewer_upload_api(request):
    """Upload an installer in pieces of at most POSVIEWER_UPLOAD_CHUNK bytes."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use POST method'}, status=405)
    if not request.user.is_superuser:
        return JsonResponse({'status': 'error', 'message': 'Only an administrator can upload an installer.'}, status=403)
    app = update_app(request)
    if app not in UPDATE_APPS:
        return unknown_update_app()
    version = str(request.GET.get('version', '')).strip()
    if not posviewer_version_key(version) or len(version) > 30:
        return JsonResponse({'status': 'error', 'message': f"The version must look like {UPDATE_APPS[app]['example']}."}, status=400)
    try:
        offset = int(request.GET.get('offset', ''))
        size = int(request.GET.get('size', ''))
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Offset and size are required.'}, status=400)
    filename = request.GET.get('filename')
    if filename and not filename.lower().startswith(UPDATE_APPS[app]['installer'].split('{')[0].lower()):
        return JsonResponse({'status': 'error', 'message': f"{filename[:100]} is not a {UPDATE_APPS[app]['name']} installer. Its name starts with {UPDATE_APPS[app]['installer'].split('{')[0]}"}, status=400)
    sha256 = str(request.GET.get('sha256', '')).strip().lower()
    if not 0 < size <= POSVIEWER_MAX_INSTALLER or len(sha256) != 64 or any(c not in '0123456789abcdef' for c in sha256):
        return JsonResponse({'status': 'error', 'message': 'The installer size or checksum is not valid.'}, status=400)
    chunk = request.body
    if len(chunk) > POSVIEWER_UPLOAD_CHUNK or offset < 0 or offset + len(chunk) > size:
        return JsonResponse({'status': 'error', 'message': 'That piece does not fit.'}, status=400)

    release, created = PosViewerRelease.objects.get_or_create(app=app, version=version, defaults={'size': size, 'sha256': sha256})
    if offset == 0:
        # (Re)start this version's upload.
        release.size, release.sha256, release.received, release.is_complete = size, sha256, 0, False
        release.uploaded_by = request.user.get_username()[:150]
    elif release.is_complete or release.size != size or release.sha256 != sha256 or offset != release.received:
        return JsonResponse({'status': 'error', 'message': 'Upload out of step: start again.', 'received': release.received}, status=409)
    path = posviewer_installer_path(release)
    partial = path.with_suffix('.part')
    with open(partial, 'wb' if offset == 0 else 'ab') as handle:
        handle.write(chunk)
    release.received = offset + len(chunk)
    if release.received == size:
        digest = hashlib.sha256()
        with open(partial, 'rb') as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(block)
        if digest.hexdigest() != sha256:
            partial.unlink(missing_ok=True)
            release.delete()
            return JsonResponse({'status': 'error', 'message': 'The uploaded file is damaged (checksum differs). Upload it again.'}, status=400)
        os.replace(partial, path)
        release.is_complete = True
    release.save()
    return JsonResponse({'status': 'ok', 'received': release.received, 'complete': release.is_complete})


def posviewer_branch_row(request):
    branch = str(request.GET.get('branch', '') or '').strip()
    if not branch:
        return None, JsonResponse({'status': 'error', 'message': 'Branch is required.'}, status=400)
    denied = branch_key_error(request, branch)
    if denied:
        return None, denied
    app = update_app(request)
    if app not in UPDATE_APPS:
        return None, unknown_update_app()
    row = PosViewerBranchUpdate.objects.filter(app=app, branch__iexact=branch).first() or PosViewerBranchUpdate(app=app, branch=branch)
    return row, None


@csrf_exempt
def branch_posviewer_update(request):
    """POSViewer asks for updates (GET, with the version on that PC) and reports progress (POST)."""
    row, denied = posviewer_branch_row(request)
    if denied:
        return denied
    now = timezone.now()
    if request.method == 'GET':
        version = str(request.GET.get('version', '')).strip()[:30]
        if row.app == 'fiscal' and not version and row.app_version:
            # Another PC of this branch, without Lora Fiscalisation: nothing to install or report there.
            return JsonResponse({'status': 'ok', 'latest': None, 'install': False})
        row.app_version = version or row.app_version
        row.checked_at = now
        if row.update_to and posviewer_version_key(row.app_version) >= posviewer_version_key(row.update_to):
            row.status, row.message, row.status_at, row.progress = 'done', f'Now running {row.app_version}.', now, 100
            row.update_to = ''
        elif not row.update_to and row.status in ('downloading', 'installing'):
            # A late report (a second PC of the branch, or a cancel just as it started) must not
            # leave the branch "Installing" for ever: that hides its Update button.
            row.status, row.message, row.status_at, row.progress = 'done', f'Now running {row.app_version}.', now, 100
        row.save()
        latest = latest_posviewer_release(row.app)
        install = bool(row.update_to and row.status in ('requested', 'downloading', 'installing') and latest)
        response = JsonResponse({'status': 'ok', 'latest': posviewer_release_payload(latest), 'install': install})
        response['Cache-Control'] = 'no-store'
        return response
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Use GET or POST method'}, status=405)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON.'}, status=400)
    status = str(payload.get('status') or '')
    if status not in POSVIEWER_UPDATE_STATUSES[1:]:
        return JsonResponse({'status': 'error', 'message': 'Unknown status.'}, status=400)
    row.status = status
    row.message = str(payload.get('message') or '')[:500]
    try:
        row.progress = max(0, min(100, int(payload.get('progress') or 0)))
    except (TypeError, ValueError):
        row.progress = 0
    if status in ('installing', 'done'):
        row.progress = 100
    row.status_at = now
    if status == 'failed':
        row.update_to = ''
    row.save()
    return JsonResponse({'status': 'ok'})


def branch_posviewer_download(request):
    row, denied = posviewer_branch_row(request)
    if denied:
        return denied
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Use GET method'}, status=405)
    latest = latest_posviewer_release(row.app)
    if latest is None or not posviewer_installer_path(latest).exists():
        return JsonResponse({'status': 'error', 'message': 'No installer uploaded.'}, status=404)
    response = FileResponse(open(posviewer_installer_path(latest), 'rb'), as_attachment=True, filename=posviewer_installer_path(latest).name)
    response['X-Lora-Version'] = latest.version
    response['X-Lora-Sha256'] = latest.sha256
    return response
