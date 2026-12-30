from collections import defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from loraApi.models import ProductCatalog, StockMovement
from loraApi.views import EARLY_CORRECTION_WINDOW


ADJUSTMENTS = {'adjusted', 'stocktake', 'maintained'}


def signed(movement):
    return -movement.quantity if movement.movement_type == 'sold' else movement.quantity


def early_corrections(movements, available):
    """Automatic corrections that were really the next sale or receipt seen early, so it was
    counted twice. Only those whose removal brings the history closer to the next balance known
    from the POS are returned."""
    found = []
    balance = None
    for index, movement in enumerate(movements):
        if movement.movement_type not in ADJUSTMENTS:
            if balance is not None:
                balance += signed(movement)
            continue
        following = movements[index + 1] if index + 1 < len(movements) else None
        if (
            balance is not None
            and movement.movement_type == 'maintained'
            and movement.source == 'pos_stock_snapshot'
            and following is not None
            and following.movement_type in {'sold', 'received'}
            and following.created_at - movement.created_at <= EARLY_CORRECTION_WINDOW
            and balance + signed(following) == movement.quantity
        ):
            kept, removed, known = movement.quantity, balance, available
            for later in movements[index + 1:]:
                if later.movement_type in ADJUSTMENTS:
                    known = later.quantity
                    break
                kept += signed(later)
                removed += signed(later)
            if abs(removed - known) < abs(kept - known):
                found.append(movement)
                continue
        balance = movement.quantity
    return found


def closing_balance(movements):
    balance = Decimal('0')
    for movement in movements:
        balance = movement.quantity if movement.movement_type in ADJUSTMENTS else balance + signed(movement)
    return balance


class Command(BaseCommand):
    help = (
        'Fix movement histories where a POS sale was counted twice, and bring every history back to '
        'the balance the branch POS last reported. Shows what it would do; add --apply to save.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--branch', default='', help='Only this branch.')
        parser.add_argument('--apply', action='store_true', help='Save the changes.')

    def handle(self, *args, **options):
        products = ProductCatalog.objects.filter(branch_confirmed=True)
        if options['branch']:
            products = products.filter(branch__iexact=options['branch'].strip())
        branches = sorted(set(products.order_by().values_list('branch', flat=True)))
        total_removed = total_corrected = 0
        for branch in branches:
            removed, corrected = self.repair_branch(branch, options['apply'])
            total_removed += removed
            total_corrected += corrected
        self.stdout.write(
            f'{"Saved" if options["apply"] else "Would save"}: {total_removed} double-counted line(s) removed, '
            f'{total_corrected} balance(s) corrected.'
        )
        if not options['apply']:
            self.stdout.write('Nothing was changed. Run again with --apply to save.')

    def repair_branch(self, branch, apply):
        with transaction.atomic():
            # The same rows a branch sync locks, so a sync cannot add movements halfway through.
            products = list(ProductCatalog.objects.select_for_update().filter(
                branch=branch, branch_confirmed=True,
            ).order_by('product_id'))
            histories = defaultdict(list)
            for movement in StockMovement.objects.filter(
                branch__iexact=branch,
            ).order_by('created_at', 'id').only(
                'id', 'product_id', 'movement_type', 'quantity', 'source', 'created_at',
            ).iterator():
                histories[movement.product_id].append(movement)
            remove_ids = []
            corrections = []
            for product in products:
                movements = histories.get(product.product_id)
                if not movements:
                    continue
                early = {movement.id for movement in early_corrections(movements, product.available_quantity)}
                remove_ids.extend(early)
                before = closing_balance(movements)
                after = closing_balance([movement for movement in movements if movement.id not in early])
                if after != product.available_quantity:
                    corrections.append(StockMovement(
                        branch=product.branch,
                        product_id=product.product_id,
                        product_name=product.product_name,
                        movement_type='maintained',
                        quantity=product.available_quantity,
                        source='pos_stock_snapshot',
                    ))
                if early or after != product.available_quantity:
                    self.stdout.write(
                        f'{branch} | {product.product_name} ({product.product_id}): history {before} -> '
                        f'{product.available_quantity}, {len(early)} double-counted line(s)'
                    )
            if apply:
                for start in range(0, len(remove_ids), 500):
                    StockMovement.objects.filter(id__in=remove_ids[start:start + 500]).delete()
                StockMovement.objects.bulk_create(corrections, batch_size=500)
        return len(remove_ids), len(corrections)
