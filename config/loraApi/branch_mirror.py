"""Carries an exact copy of each branch POS's receipts, payments, shifts, stock and products to the Main PC.

Every branch cuts its tables into small blocks and sends a fingerprint (SHA-256) of each block.
Lora answers with the blocks it is missing, so only changes travel. The Main PC compares the same
fingerprints, so it can always be brought back to exactly what the branches have.

A branch may only write its own blocks (branch key); only the Main PC may read them (the MAIN key).
"""
import base64
import binascii
import hashlib
import json
import zlib

from django.db import transaction
from django.db.models import F
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .models import BranchMirror, BranchMirrorChunk
from .views import branch_key_error, isolated_product_branches, retry_on_database_lock

MAIN_KEY_NAME = 'MAIN'
TABLES = {
    'Products', 'ProductStockBalances', 'Movement', 'PaymentMethodsActual', 'InvoiceNumbersSales',
    'CreditNoteNumbers', 'ShiftDetail', 'Branches',
}
MAX_CHUNKS_PER_UPLOAD = 50
MAX_CHUNKS_PER_DOWNLOAD = 40
MAX_CHUNK_BYTES = 8 * 1024 * 1024
MAX_NEEDED = 400
# A POSViewer pointed at a new or wrong database would otherwise wipe the branch's copy.
GUARD_MIN_BLOCKS = 10


def _error(message, status=400):
    return JsonResponse({'status': 'error', 'message': message}, status=status)


def _payload(request):
    try:
        payload = json.loads(request.body or '{}')
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _mirror_for(branch):
    """The branch's record, locked. Call inside a transaction."""
    mirror = BranchMirror.objects.select_for_update().filter(branch__iexact=branch).first()
    if mirror is None:
        BranchMirror.objects.get_or_create(branch=branch)
        mirror = BranchMirror.objects.select_for_update().get(branch=branch)
    return mirror


def _fingerprints(mirror):
    return {
        (table, bucket): digest
        for table, bucket, digest in mirror.chunks.values_list('table_name', 'bucket', 'content_hash')
    }


@csrf_exempt
@retry_on_database_lock
def branch_mirror_manifest(request):
    """A branch lists the fingerprints of its blocks; the answer is the blocks to send.

    With full=true the list is everything the branch has, so blocks left out of it are dropped.
    """
    if request.method != 'POST':
        return _error('Use POST method', 405)
    payload = _payload(request)
    branch = str((payload or {}).get('branch', '')).strip()
    tables = (payload or {}).get('tables')
    if not branch or not isinstance(tables, dict) or not set(tables) <= TABLES:
        return _error('Branch and a list of known tables are required.')
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    try:
        sent = {
            (table, int(bucket)): str(digest)
            for table, buckets in tables.items() for bucket, digest in buckets.items()
        }
    except (AttributeError, TypeError, ValueError):
        return _error('The block list could not be read.')
    full = payload.get('full') is True
    if full and set(tables) != TABLES:
        return _error('A full list must name every table.')

    with transaction.atomic():
        mirror = _mirror_for(branch)
        known = _fingerprints(mirror)
        needed = [key for key, digest in sent.items() if known.get(key) != digest]
        if full:
            gone = [key for key in known if key not in sent]
            history = [key for key in known if key[0] == 'Movement']
            lost = [key for key in gone if key[0] == 'Movement']
            if len(history) >= GUARD_MIN_BLOCKS and len(lost) * 2 > len(history):
                return _error(
                    f'{branch} now has less than half of the sales history Lora already holds, so nothing was '
                    'changed. Check that POSViewer is connected to the right database. If this is correct, '
                    f'delete {branch} under "Branch mirrors" in Lora admin and it will be sent again.', 409)
            for table, bucket in gone:
                mirror.chunks.filter(table_name=table, bucket=bucket).delete()
            if gone:
                mirror.version += 1
            mirror.last_full_at = timezone.now()
            mirror.complete = not needed
        mirror.last_seen_at = timezone.now()
        mirror.save()
    needed.sort()
    return JsonResponse({
        'status': 'ok',
        'needed': [{'table': table, 'bucket': bucket} for table, bucket in needed[:MAX_NEEDED]],
        'remaining': len(needed),
    })


def _read_chunk(item):
    """A checked (table, bucket, fingerprint, row count, compressed bytes), or ValueError."""
    table = item['table']
    if table not in TABLES:
        raise ValueError('unknown table')
    data = base64.b64decode(item['data'], validate=True)
    unpacker = zlib.decompressobj(31)
    content = unpacker.decompress(data, MAX_CHUNK_BYTES + 1)
    if len(content) > MAX_CHUNK_BYTES or not unpacker.eof:
        raise ValueError('too large or cut off')
    digest = hashlib.sha256(content).hexdigest()
    if digest != item['hash']:
        raise ValueError('fingerprint does not match')
    parsed = json.loads(content)
    width = len(parsed['columns'])
    if any(len(row) != width for row in parsed['rows']):
        raise ValueError('uneven rows')
    return table, int(item['bucket']), digest, len(parsed['rows']), data


@csrf_exempt
@retry_on_database_lock
def branch_mirror_upload(request):
    if request.method != 'POST':
        return _error('Use POST method', 405)
    payload = _payload(request)
    branch = str((payload or {}).get('branch', '')).strip()
    items = (payload or {}).get('chunks')
    if not branch or not isinstance(items, list) or len(items) > MAX_CHUNKS_PER_UPLOAD:
        return _error(f'Branch and at most {MAX_CHUNKS_PER_UPLOAD} blocks are required.')
    denied = branch_key_error(request, branch)
    if denied:
        return denied
    try:
        chunks = [_read_chunk(item) for item in items]
    except (KeyError, TypeError, ValueError, binascii.Error, zlib.error) as error:
        return _error(f'A block could not be read: {error}')
    now = timezone.now()
    with transaction.atomic():
        mirror = _mirror_for(branch)
        BranchMirrorChunk.objects.bulk_create(
            [
                BranchMirrorChunk(
                    mirror=mirror, table_name=table, bucket=bucket, content_hash=digest,
                    row_count=rows, data=data, updated_at=now,
                )
                for table, bucket, digest, rows, data in {(c[0], c[1]): c for c in chunks}.values()
            ],
            update_conflicts=True,
            unique_fields=['mirror', 'table_name', 'bucket'],
            update_fields=['content_hash', 'row_count', 'data', 'updated_at'],
        )
        if chunks:
            BranchMirror.objects.filter(pk=mirror.pk).update(version=F('version') + 1, last_seen_at=now)
    return JsonResponse({'status': 'ok', 'saved': len(chunks)})


def main_mirror_overview(request):
    """For the Main PC: every branch and the version of its copy, or one branch's block list."""
    denied = branch_key_error(request, MAIN_KEY_NAME)
    if denied:
        return denied
    branch = str(request.GET.get('branch', '')).strip()
    if branch:
        mirror = BranchMirror.objects.filter(branch__iexact=branch).first()
        if mirror is None:
            return _error('This branch has not sent anything yet.', 404)
        # The version is read first: a block saved meanwhile only causes one more look.
        return JsonResponse({
            'status': 'ok', 'branch': mirror.branch, 'version': mirror.version,
            'chunks': [
                {'table': table, 'bucket': bucket, 'hash': digest}
                for (table, bucket), digest in sorted(_fingerprints(mirror).items())
            ],
        })
    own = isolated_product_branches()
    return JsonResponse({'status': 'ok', 'branches': [
        {
            'id': mirror.pk,
            'branch': mirror.branch,
            'version': mirror.version,
            'complete': mirror.complete,
            'own_products': mirror.branch.strip().lower() in own,
            'last_seen_at': mirror.last_seen_at.isoformat() if mirror.last_seen_at else None,
        }
        for mirror in BranchMirror.objects.order_by('pk')
    ]})


@csrf_exempt
def main_mirror_download(request):
    """The blocks the Main PC asked for."""
    if request.method != 'POST':
        return _error('Use POST method', 405)
    denied = branch_key_error(request, MAIN_KEY_NAME)
    if denied:
        return denied
    payload = _payload(request)
    items = (payload or {}).get('chunks')
    if not isinstance(items, list) or len(items) > MAX_CHUNKS_PER_DOWNLOAD:
        return _error(f'Ask for at most {MAX_CHUNKS_PER_DOWNLOAD} blocks.')
    mirror = BranchMirror.objects.filter(branch__iexact=str(payload.get('branch', '')).strip()).first()
    if mirror is None:
        return _error('This branch has not sent anything yet.', 404)
    try:
        wanted = {(str(item['table']), int(item['bucket'])) for item in items}
    except (KeyError, TypeError, ValueError):
        return _error('The block list could not be read.')
    rows = mirror.chunks.filter(
        table_name__in={table for table, _ in wanted}, bucket__in={bucket for _, bucket in wanted},
    )
    return JsonResponse({'status': 'ok', 'chunks': [
        {
            'table': chunk.table_name, 'bucket': chunk.bucket, 'hash': chunk.content_hash,
            'data': base64.b64encode(bytes(chunk.data)).decode('ascii'),
        }
        for chunk in rows if (chunk.table_name, chunk.bucket) in wanted
    ]})
