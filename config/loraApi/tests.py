import os
from decimal import Decimal
from datetime import datetime, timedelta, timezone as datetime_timezone
import re
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.contrib.auth import authenticate, get_user_model
from django.core.management import call_command
from loraApi.state_store import load_state
from django.utils import timezone
from loraApi.models import BranchProductRemoval, BranchVisibility, BranchHeartbeat, DeletedProductSighting, DeletionRecord, InvoiceReprintRequest, MainStockBalance, ProductCatalog, ProductDeletionRequest, ProductRename, ProductRenameBranch, RenameIgnoredBranch, SalesReportRequest, SalesReportSchedule, StockMovement, StockTransfer
import importlib
import json


from django.core.cache import cache

# Migration 0043 removes these test branches from renames and deletions on the live
# site. The tests use BranchA as a normal branch, so clear that once for the test run.
TEST_BRANCH_MIGRATION = importlib.import_module('loraApi.migrations.0043_remove_test_branches_from_deletions')
MINI_MARKET_RETURNS_MIGRATION = importlib.import_module('loraApi.migrations.0046_mini_market_returns_to_sale_day')


def setUpModule():
	RenameIgnoredBranch.objects.filter(branch__in=TEST_BRANCH_MIGRATION.TEST_BRANCHES, removed_by='setup').delete()
class ProductDeletionTests(TestCase):
	def setUp(self):
		self.password = 'ProductDeletePass4182!'
		admin = get_user_model().objects.create_superuser(username='product-delete-admin', password=self.password)
		self.client.force_login(admin)
		ProductCatalog.objects.create(branch='BranchA', product_id=3001, product_name='Branch Product')
		ProductCatalog.objects.create(branch='BranchB', product_id=3001, product_name='Branch Product')
		ProductCatalog.objects.create(branch='MAIN', product_id=3001, product_name='Branch Product')

	def test_health_route_is_available_without_api_prefix(self):
		response = self.client.get('/health/')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['status'], 'ok')
		self.assertEqual(response.json()['service'], 'Lora API Gateway')

	def test_deletion_requires_the_current_users_password(self):
		for password in ['', 'not-the-password']:
			with self.subTest(password='missing' if not password else 'incorrect'):
				response = self.client.post(
					'/api/products/delete/',
					data=json.dumps({'branch': 'BranchA', 'product_id': 3001, 'password': password}),
					content_type='application/json',
				)
				self.assertEqual(response.status_code, 403)
		self.assertFalse(ProductDeletionRequest.objects.exists())

	def test_deletion_is_queued_for_all_branches_with_the_selected_product_id(self):
		response = self.client.post(
			'/api/products/delete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 3001, 'password': self.password}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['branch'], 'BranchA')
		deletions = response.json()['deletions']
		self.assertEqual(response.json()['branches'], ['BranchA', 'BranchB'])
		request_ids = {item['branch']: item['request_id'] for item in deletions}
		self.assertEqual(self.client.get('/api/products/?branch=BranchA').json()['products'], [])
		self.assertEqual(self.client.get('/api/products/?branch=BranchB').json()['products'], [])
		self.assertEqual(self.client.get('/api/products/?branch=MAIN').json()['products'], [])
		self.assertTrue(ProductCatalog.objects.filter(branch='MAIN', product_id=3001).exists())
		self.assertEqual(self.client.get('/api/branch-sync/?branch=BranchA').json()['pending_product_deletions'], [{
			'request_id': request_ids['BranchA'],
			'branch': 'BranchA',
			'product_id': 3001,
			'product_name': 'Branch Product',
		}])
		self.assertEqual(self.client.get('/api/branch-sync/?branch=BranchB').json()['pending_product_deletions'], [{
			'request_id': request_ids['BranchB'],
			'branch': 'BranchB',
			'product_id': 3001,
			'product_name': 'Branch Product',
		}])

		for target_branch in ('BranchA', 'BranchB'):
			with self.subTest(branch=target_branch):
				complete = self.client.post(
					'/api/products/delete/complete/',
					data=json.dumps({
						'request_id': request_ids[target_branch],
						'branch': target_branch,
						'success': True,
					}),
					content_type='application/json',
				)
				self.assertEqual(complete.status_code, 200)
				self.assertEqual(
					ProductDeletionRequest.objects.get(pk=request_ids[target_branch]).status,
					'completed',
				)

		self.assertFalse(ProductCatalog.objects.filter(branch='BranchA', product_id=3001).exists())
		self.assertFalse(ProductCatalog.objects.filter(branch='BranchB', product_id=3001).exists())
		self.assertTrue(ProductCatalog.objects.filter(branch='MAIN', product_id=3001).exists())

	def test_restore_queues_product_reactivation_for_all_branches(self):
		BranchHeartbeat.objects.create(
			branch='Offline Branch',
			last_seen=timezone.now() - timedelta(days=1),
		)
		deletions = []
		for branch in ('BranchA', 'BranchB'):
			deletion = ProductDeletionRequest.objects.create(
				branch=branch,
				product_id=3001,
				product_name='Branch Product',
				status='completed',
			)
			deletions.append(deletion)
			complete = self.client.post(
				'/api/products/delete/complete/',
				data=json.dumps({
					'request_id': deletion.pk,
					'branch': branch,
					'success': True,
				}),
				content_type='application/json',
			)
			self.assertEqual(complete.status_code, 200)

		response = self.client.post(
			'/api/products/restore/',
			data=json.dumps({'product_id': 3001}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['branches'], ['BranchA', 'BranchB', 'Offline Branch'])
		self.assertEqual(
			set(ProductDeletionRequest.objects.values_list('status', flat=True)),
			{'restored'},
		)
		self.assertEqual(
			{product['product_id'] for product in self.client.get('/api/products/shared/').json()['products']},
			{3001},
		)
		self.assertEqual(
			{product['restore_status'] for product in self.client.get('/api/products/deleted/').json()['products']},
			{'queued'},
		)

		for branch in ('BranchA', 'BranchB', 'Offline Branch'):
			with self.subTest(branch=branch):
				sync = self.client.get(f'/api/branch-sync/?branch={branch}').json()
				self.assertEqual(len(sync['pending_product_creations']), 1)
				self.assertEqual(sync['pending_product_creations'][0]['branch'], branch)
				self.assertEqual(sync['pending_product_creations'][0]['product_id'], 3001)
				self.assertEqual(sync['pending_product_creations'][0]['product_name'], 'Branch Product')
				self.assertEqual(sync['pending_product_deletions'], [])
				self.assertEqual(self.client.get(f'/api/products/?branch={branch}').json()['products'], [])

				complete = self.client.post(
					'/api/products/create/complete/',
					data=json.dumps({
						'branch': branch,
						'product_id': 3001,
						'actual_product_id': 3001,
						'success': True,
					}),
					content_type='application/json',
				)
				self.assertEqual(complete.status_code, 200)
				self.assertTrue(ProductCatalog.objects.get(branch=branch, product_id=3001).branch_confirmed)
				self.assertEqual(len(self.client.get(f'/api/products/?branch={branch}').json()['products']), 1)
				if branch == 'BranchA':
					self.assertEqual(
						{product['restore_status'] for product in self.client.get('/api/products/deleted/').json()['products']},
						{'queued'},
					)

		self.assertEqual(
			{product['restore_status'] for product in self.client.get('/api/products/deleted/').json()['products']},
			{'restored'},
		)

	def test_deletion_targets_product_id_not_product_name(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=3002, product_name='Branch Product')
		ProductCatalog.objects.create(branch='BranchB', product_id=3002, product_name='Branch Product')

		response = self.client.post(
			'/api/products/delete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 3001, 'password': self.password}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['product_id'], 3001)
		self.assertTrue(ProductCatalog.objects.filter(branch='BranchA', product_id=3002).exists())
		self.assertTrue(ProductCatalog.objects.filter(branch='BranchB', product_id=3002).exists())
		self.assertEqual(
			set(ProductDeletionRequest.objects.values_list('product_id', flat=True)),
			{3001},
		)

	def test_reconnected_branch_snapshot_does_not_restore_a_deleted_product(self):
		deletion = ProductDeletionRequest.objects.create(
			branch='BranchB', product_id=3001, product_name='Branch Product',
		)
		completed = self.client.post(
			'/api/products/delete/complete/',
			data=json.dumps({
				'request_id': deletion.pk,
				'branch': 'BranchB',
				'success': True,
			}),
			content_type='application/json',
		)
		self.assertEqual(completed.status_code, 200)

		response = self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({
				'branch': 'BranchB',
				'products': [{
					'product_id': 3001,
					'product_name': 'Branch Product',
					'available_quantity': '0',
				}],
			}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['updated'], 0)
		self.assertFalse(ProductCatalog.objects.filter(branch='BranchB', product_id=3001).exists())
		self.assertEqual(ProductDeletionRequest.objects.get(pk=deletion.pk).status, 'completed')

	def test_deletion_includes_registered_and_historical_offline_branches(self):
		BranchHeartbeat.objects.create(branch='Offline Heartbeat Branch', last_seen=timezone.now() - timedelta(days=30))
		StockMovement.objects.create(
			branch='Legacy Stock Branch',
			product_id=900,
			product_name='Unrelated product',
			movement_type='received',
			quantity=1,
		)
		DeletionRecord.objects.create(
			deletion_id='legacy-branch-cancel',
			branch='Legacy Cancellation Branch',
			invoice='INV-OLD',
			status='processed',
		)

		response = self.client.post(
			'/api/products/delete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 3001, 'password': self.password}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(
			set(response.json()['branches']),
			{'BranchA', 'BranchB', 'Offline Heartbeat Branch', 'Legacy Stock Branch', 'Legacy Cancellation Branch'},
		)
		self.assertEqual(
			set(ProductDeletionRequest.objects.values_list('branch', flat=True)),
			set(response.json()['branches']),
		)

	def test_deletion_queues_during_creation_and_waits_for_final_product_id(self):
		pending_product = ProductCatalog.objects.get(branch='BranchB', product_id=3001)
		pending_product.branch_confirmed = False
		pending_product.pending_product_creation = True
		pending_product.save(update_fields=['branch_confirmed', 'pending_product_creation', 'updated_at'])

		response = self.client.post(
			'/api/products/delete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 3001, 'password': self.password}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		branch_poll = self.client.get('/api/branch-sync/?branch=BranchB').json()
		self.assertEqual(branch_poll['pending_product_creations'][0]['product_id'], 3001)
		self.assertEqual(branch_poll['pending_product_deletions'], [])

		creation_complete = self.client.post(
			'/api/products/create/complete/',
			data=json.dumps({
				'branch': 'BranchB',
				'product_id': 3001,
				'actual_product_id': 9001,
				'success': True,
			}),
			content_type='application/json',
		)

		self.assertEqual(creation_complete.status_code, 200)
		deletion = ProductDeletionRequest.objects.get(branch='BranchB')
		self.assertEqual(deletion.product_id, 9001)
		next_poll = self.client.get('/api/branch-sync/?branch=BranchB').json()
		self.assertEqual(next_poll['pending_product_deletions'][0]['product_id'], 9001)

	def test_deletion_is_rejected_if_any_branch_has_an_active_transfer(self):
		StockTransfer.objects.create(
			transfer_id='branch-b-transfer',
			branch='BranchB',
			product_id=3001,
			product_name='Branch Product',
			quantity=1,
			status='processing',
		)

		response = self.client.post(
			'/api/products/delete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 3001, 'password': self.password}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 409)
		self.assertFalse(ProductDeletionRequest.objects.exists())
		self.assertEqual(len(self.client.get('/api/products/?branch=BranchA').json()['products']), 1)
		self.assertEqual(len(self.client.get('/api/products/?branch=BranchB').json()['products']), 1)

	def test_deleted_products_page_and_api_show_completed_deletions(self):
		completed = ProductDeletionRequest.objects.create(
			branch='BranchA', product_id=3001, product_name='Branch Product',
			requested_by='product-delete-admin', status='completed',
		)
		ProductDeletionRequest.objects.create(
			branch='BranchB', product_id=3001, product_name='Pending product', status='pending',
		)

		page = self.client.get('/products/deleted/')
		response = self.client.get('/api/products/deleted/')

		self.assertEqual(page.status_code, 200)
		self.assertContains(page, 'Deleted products')
		self.assertEqual(len(response.json()['products']), 2)
		self.assertEqual(
			{item['status'] for item in response.json()['products']},
			{'completed', 'pending'},
		)
		self.assertIn(
			'Branch Product',
			{item['product_name'] for item in response.json()['products']},
		)
		self.assertContains(page, 'Sync status')
		self.assertContains(page, 'Movements')
		self.assertContains(page, 'Tick the branches that should sell it again.')

	def test_deleted_products_api_returns_every_deleted_product(self):
		ProductDeletionRequest.objects.bulk_create([
			ProductDeletionRequest(branch=f'Branch{branch}', product_id=9000 + product, product_name=f'Product {product}', status='completed')
			for product in range(60) for branch in range(12)
		])
		products = self.client.get('/api/products/deleted/').json()['products']
		self.assertEqual(len({item['product_id'] for item in products}), 60)
		self.assertEqual(len(products), 720)

	def test_deleted_product_is_hidden_globally_while_its_movements_remain(self):
		deletion = ProductDeletionRequest.objects.create(
			branch='BranchA', product_id=3001, product_name='Branch Product',
		)
		StockMovement.objects.create(
			branch='BranchB', product_id=3001, product_name='Branch Product',
			movement_type='received', quantity=4, source='historical receipt',
		)

		completed = self.client.post(
			'/api/products/delete/complete/',
			data=json.dumps({
				'request_id': deletion.pk,
				'branch': 'BranchA',
				'success': True,
			}),
			content_type='application/json',
		)
		self.assertEqual(completed.status_code, 200)

		self.assertEqual(self.client.get('/api/products/?branch=MAIN').json()['products'], [])
		self.assertEqual(self.client.get('/api/products/?branch=BranchB').json()['products'], [])
		self.assertNotIn(
			3001,
			[item['product_id'] for item in self.client.get('/api/products/shared/').json()['products']],
		)
		self.assertNotIn(
			3001,
			[item['product_id'] for item in self.client.get('/api/products/inbox/').json()['products']],
		)
		self.assertNotIn(
			3001,
			[item['product_id'] for item in self.client.get('/api/stock/product-matrix/').json()['products']],
		)
		self.assertNotIn(
			3001,
			[item['product_id'] for item in self.client.get('/api/stock/summary/?branch=BranchB').json()['products']],
		)

		movements = self.client.get('/api/stock/movements/history/', {
			'branch': 'BranchB',
			'product_id': 3001,
		})
		self.assertEqual(movements.status_code, 200)
		self.assertEqual(len(movements.json()['movements']), 1)
		self.assertEqual(movements.json()['movements'][0]['source'], 'historical receipt')

		published = self.client.post(
			'/api/products/publish/',
			data=json.dumps({'products': [{
				'branch': 'BranchC',
				'product_id': 3001,
				'product_name': 'Branch Product',
				'available_quantity': 7,
			}]}),
			content_type='application/json',
		)
		self.assertEqual(published.status_code, 200)
		self.assertEqual(published.json()['updated'], 0)
		self.assertFalse(ProductCatalog.objects.filter(branch='BranchC', product_id=3001).exists())

	def test_stock_page_shows_delete_password_tax_and_history_controls(self):
		response = self.client.get('/stock/')

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'Delete from all branches')
		self.assertContains(response, 'Your account password')
		self.assertContains(response, 'Save tax')
		self.assertContains(response, '/products/deleted/')
		self.assertContains(response, 'offline or reconnecting; no transfer was sent.')
		self.assertContains(response, 'Adjust all product movements')
		self.assertContains(response, 'movement-adjustment-confirm-dialog')
		self.assertContains(response, 'Your login PIN / account password')
		self.assertContains(response, '/stock/movement-adjustments/')
		self.assertContains(response, 'stocktake-cancel-all')
		self.assertContains(response, 'stocktake-product-list')


class ProductTaxRateTests(TestCase):
	def setUp(self):
		admin = get_user_model().objects.create_superuser(username='product-tax-admin', password='ProductTaxPass4182!')
		self.client.force_login(admin)

	def test_tax_rate_updates_confirmed_products_and_shared_pos_feed(self):
		for branch in ['BranchA', 'BranchB', 'MAIN']:
			ProductCatalog.objects.create(branch=branch, product_id=401, product_name='Tax Product', tax_rate='5.00')
		ProductCatalog.objects.create(
			branch='BranchPending', product_id=401, product_name='Tax Product',
			tax_rate='5.00', branch_confirmed=False,
		)
		response = self.client.post(
			'/api/products/tax-rate/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 401, 'tax_rate': '7.50'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		for branch in ['BranchA', 'BranchB', 'MAIN']:
			self.assertEqual(str(ProductCatalog.objects.get(branch=branch, product_id=401).tax_rate), '7.50')
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchPending', product_id=401).tax_rate), '5.00')
		shared = next(item for item in self.client.get('/api/products/shared/').json()['products'] if item['product_id'] == 401)
		self.assertEqual(shared['tax_rate'], '7.50')

	def _save_cost(self, cost_price, branch='BranchA', product_id=501):
		return self.client.post(
			'/api/products/cost-price/',
			data=json.dumps({'branch': branch, 'product_id': product_id, 'cost_price': cost_price}),
			content_type='application/json',
		)

	def _snapshot_cost(self, branch, cost_price):
		return self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': branch, 'products': [{
				'product_id': 501, 'product_name': 'Cost Product', 'available_quantity': 5, 'cost_price': cost_price,
			}]}),
			content_type='application/json',
		)

	def _shared_cost(self):
		shared = next(item for item in self.client.get('/api/products/shared/').json()['products'] if item['product_id'] == 501)
		return shared.get('cost_price')

	def test_cost_price_is_saved_for_every_branch_and_sent_to_pos(self):
		for branch, cost in [('BranchA', '2.00'), ('BranchB', '3.00'), ('MAIN', '2.50')]:
			ProductCatalog.objects.create(branch=branch, product_id=501, product_name='Cost Product', available_quantity=5, cost_price=cost)
		ProductCatalog.objects.create(branch='BranchPending', product_id=501, product_name='Cost Product', branch_confirmed=False)
		self.assertIsNone(self._shared_cost())

		response = self._save_cost('4.255')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['cost_price'], '4.26')
		self.assertEqual(response.json()['branch_count'], 2)
		for branch in ['BranchA', 'BranchB', 'MAIN']:
			product = ProductCatalog.objects.get(branch=branch, product_id=501)
			self.assertEqual((str(product.cost_price), str(product.pending_cost_price)), ('4.26', '4.26'))
		self.assertIsNone(ProductCatalog.objects.get(branch='BranchPending', product_id=501).cost_price)
		self.assertEqual(self._shared_cost(), '4.26')

	def test_branch_with_old_cost_does_not_undo_the_web_cost(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=501, product_name='Cost Product', available_quantity=5, cost_price='2.00')
		self._save_cost('4.00')
		self._snapshot_cost('BranchA', '2.00')
		product = ProductCatalog.objects.get(branch='BranchA', product_id=501)
		self.assertEqual((str(product.cost_price), str(product.pending_cost_price)), ('4.00', '4.00'))

		self._snapshot_cost('BranchA', '4')
		product = ProductCatalog.objects.get(branch='BranchA', product_id=501)
		self.assertEqual(str(product.cost_price), '4.00')
		self.assertIsNone(product.pending_cost_price)

	def test_pos_reports_its_cost_when_none_is_waiting(self):
		self._snapshot_cost('BranchA', '1.5')
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=501).cost_price), '1.50')
		self._snapshot_cost('BranchA', '1.75')
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=501).cost_price), '1.75')
		self._snapshot_cost('BranchA', 'bad')
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=501).cost_price), '1.75')
		self.assertIsNone(self._shared_cost())

	def test_cost_price_rejects_negative_and_main(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=501, product_name='Cost Product')
		ProductCatalog.objects.create(branch='MAIN', product_id=501, product_name='Cost Product')
		self.assertEqual(self._save_cost('-1').status_code, 400)
		self.assertEqual(self._save_cost('abc').status_code, 400)
		self.assertEqual(self._save_cost('NaN').status_code, 400)
		self.assertEqual(self._save_cost('1', branch='MAIN').status_code, 400)
		self.assertIsNone(ProductCatalog.objects.get(branch='BranchA', product_id=501).cost_price)

	def test_adjust_all_costs_uses_the_chosen_branch(self):
		rows = [
			('BranchA', 601, '2.00', True), ('BranchA', 602, '5.00', True), ('BranchA', 603, None, True),
			('BranchB', 601, '3.00', True), ('BranchB', 602, '5.00', True), ('BranchB', 603, '9.00', True),
			('BranchC', 601, None, True), ('MAIN', 601, '1.00', True), ('BranchPending', 601, '7.00', False),
		]
		for branch, product_id, cost, confirmed in rows:
			ProductCatalog.objects.create(branch=branch, product_id=product_id, product_name=f'P{product_id}', cost_price=cost, branch_confirmed=confirmed)

		response = self.client.post('/api/products/cost-price/copy-branch/', data=json.dumps({'branch': 'brancha'}), content_type='application/json')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['products'], 2)
		self.assertEqual(response.json()['updated_rows'], 3)
		self.assertEqual(response.json()['branch_count'], 2)
		cost = lambda branch, product_id: ProductCatalog.objects.get(branch=branch, product_id=product_id)
		for branch in ['BranchB', 'BranchC', 'MAIN']:
			self.assertEqual((str(cost(branch, 601).cost_price), str(cost(branch, 601).pending_cost_price)), ('2.00', '2.00'))
		self.assertIsNone(cost('BranchB', 602).pending_cost_price)
		self.assertEqual(str(cost('BranchB', 603).cost_price), '9.00')
		self.assertEqual(str(cost('BranchPending', 601).cost_price), '7.00')
		self.assertIsNone(cost('BranchA', 601).pending_cost_price)
		shared = {item['product_id']: item.get('cost_price') for item in self.client.get('/api/products/shared/').json()['products']}
		self.assertEqual(shared[601], '2.00')

		again = self.client.post('/api/products/cost-price/copy-branch/', data=json.dumps({'branch': 'BranchA'}), content_type='application/json')
		self.assertEqual(again.json()['updated_rows'], 0)

	def test_adjust_all_costs_can_skip_zero_costs(self):
		for branch, product_id, cost in [('BranchA', 621, '0.00'), ('BranchA', 622, '4.00'), ('BranchB', 621, '3.00'), ('BranchB', 622, '1.00')]:
			ProductCatalog.objects.create(branch=branch, product_id=product_id, product_name=f'P{product_id}', cost_price=cost)
		response = self.client.post('/api/products/cost-price/copy-branch/', data=json.dumps({'branch': 'BranchA', 'skip_zero': True}), content_type='application/json')
		self.assertEqual(response.json()['products'], 1)
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchB', product_id=621).cost_price), '3.00')
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchB', product_id=622).cost_price), '4.00')
		ProductCatalog.objects.filter(branch='BranchA', product_id=622).update(cost_price=0)
		only_zero = self.client.post('/api/products/cost-price/copy-branch/', data=json.dumps({'branch': 'BranchA', 'skip_zero': True}), content_type='application/json')
		self.assertEqual(only_zero.status_code, 400)

	def test_cost_progress_shows_each_branch(self):
		from django.utils import timezone
		BranchHeartbeat.objects.create(branch='BranchA', last_seen=timezone.now())
		BranchHeartbeat.objects.create(branch='BranchB', last_seen=timezone.now() - timedelta(hours=2))
		for branch, product_id, cost in [('BranchA', 631, '2.00'), ('BranchA', 632, '2.00'), ('BranchB', 631, '1.00'), ('BranchC', 631, None), ('BranchD', 631, '3.00')]:
			ProductCatalog.objects.create(branch=branch, product_id=product_id, product_name=f'P{product_id}', cost_price=cost)
		ProductCatalog.objects.filter(branch__in=['BranchA', 'BranchB', 'BranchC'], product_id=631).update(cost_price='5.00', pending_cost_price='5.00')

		data = self.client.get('/api/products/cost-price/progress/').json()

		states = {item['branch']: (item['state'], item['waiting']) for item in data['branches']}
		self.assertEqual(states['BranchA'], ('updating', 1))
		self.assertEqual(states['BranchB'], ('needs_update', 1))
		self.assertEqual(states['BranchC'], ('needs_update', 1))
		self.assertEqual(states['BranchD'], ('done', 0))
		self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchA', 'products': [{'product_id': 631, 'product_name': 'P631', 'available_quantity': 0, 'cost_price': '5'}]}),
			content_type='application/json',
		)
		states = {item['branch']: item['state'] for item in self.client.get('/api/products/cost-price/progress/').json()['branches']}
		self.assertEqual(states['BranchA'], 'done')

	def test_cancel_cost_updates_puts_the_old_cost_back(self):
		for branch, cost in [('BranchA', '2.00'), ('BranchB', '3.00'), ('BranchC', None)]:
			ProductCatalog.objects.create(branch=branch, product_id=641, product_name='P641', cost_price=cost)
		self._save_cost('6.00', product_id=641)
		self._save_cost('7.00', product_id=641)
		cost = lambda branch: ProductCatalog.objects.get(branch=branch, product_id=641)
		self.assertEqual(str(cost('BranchB').previous_cost_price), '3.00')

		one = self.client.post('/api/products/cost-price/cancel/', data=json.dumps({'branch': 'branchb'}), content_type='application/json')
		self.assertEqual(one.json()['cancelled'], 1)
		self.assertEqual((str(cost('BranchB').cost_price), cost('BranchB').pending_cost_price), ('3.00', None))
		self.assertEqual(str(cost('BranchA').pending_cost_price), '7.00')

		self.client.post('/api/products/cost-price/cancel/', data=json.dumps({}), content_type='application/json')
		self.assertEqual((str(cost('BranchA').cost_price), cost('BranchA').pending_cost_price), ('2.00', None))
		self.assertIsNone(cost('BranchC').cost_price)
		shared = next(item for item in self.client.get('/api/products/shared/').json()['products'] if item['product_id'] == 641)
		self.assertNotIn('cost_price', shared)

	def test_adjust_all_costs_needs_reported_costs(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=611, product_name='P611')
		response = self.client.post('/api/products/cost-price/copy-branch/', data=json.dumps({'branch': 'BranchA'}), content_type='application/json')
		self.assertEqual(response.status_code, 400)
		self.assertEqual(self.client.post('/api/products/cost-price/copy-branch/', data=json.dumps({'branch': 'MAIN'}), content_type='application/json').status_code, 400)

	def test_tax_rate_rejects_values_over_one_hundred(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=402, product_name='Tax Product')
		response = self.client.post(
			'/api/products/tax-rate/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 402, 'tax_rate': '100.01'}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 400)
		self.assertEqual(str(ProductCatalog.objects.get(product_id=402).tax_rate), '0.00')


class ProductRenameTests(TestCase):
	def setUp(self):
		admin = get_user_model().objects.create_superuser(username='product-rename-admin', password='ProductRenamePass4182!')
		self.client.force_login(admin)
		for branch in ['BranchA', 'BranchB', 'MAIN']:
			ProductCatalog.objects.create(branch=branch, product_id=501, product_name='Old Name', available_quantity=4)
		MainStockBalance.objects.create(product_id=501, product_name='Old Name', quantity=4)

	def rename(self, name, product_id=501):
		return self.client.post(
			'/api/products/rename/',
			data=json.dumps({'product_id': product_id, 'product_name': name}),
			content_type='application/json',
		)

	def snapshot(self, name):
		return self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchA', 'products': [{
				'product_id': 501, 'product_name': name, 'available_quantity': 4,
			}]}),
			content_type='application/json',
		)

	def test_rename_updates_every_branch_and_the_shared_pos_feed(self):
		response = self.rename('  New   Name ')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['old_name'], 'Old Name')
		self.assertEqual(set(ProductCatalog.objects.values_list('product_name', flat=True)), {'New Name'})
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=501).pending_product_name, 'New Name')
		self.assertEqual(ProductCatalog.objects.get(branch='MAIN', product_id=501).pending_product_name, 'New Name')
		self.assertEqual(MainStockBalance.objects.get(product_id=501).product_name, 'New Name')
		shared = self.client.get('/api/products/shared/').json()['products']
		self.assertEqual([item['product_name'] for item in shared if item['product_id'] == 501], ['New Name'])

	def test_pos_snapshot_with_old_name_does_not_undo_rename(self):
		self.rename('New Name')

		self.assertEqual(self.snapshot('Old Name').status_code, 200)
		product = ProductCatalog.objects.get(branch='BranchA', product_id=501)
		self.assertEqual(product.product_name, 'New Name')
		self.assertEqual(product.pending_product_name, 'New Name')

	def test_pos_snapshot_with_new_name_confirms_rename(self):
		self.rename('New Name')

		self.assertEqual(self.snapshot('new name').status_code, 200)
		product = ProductCatalog.objects.get(branch='BranchA', product_id=501)
		self.assertEqual(product.pending_product_name, '')
		self.assertEqual(self.snapshot('Renamed In Quantum').status_code, 200)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=501).product_name, 'Renamed In Quantum')

	def rename_status(self):
		response = self.client.get('/api/products/renames/?product_id=501')
		self.assertEqual(response.status_code, 200)
		renames = response.json()['renames']
		return renames, {item['branch']: item['state'] for item in renames[0]['branches']}

	def test_rename_lists_every_branch_including_offline_ones(self):
		BranchHeartbeat.objects.create(branch='BranchA', last_seen=timezone.now())
		BranchHeartbeat.objects.create(branch='BranchC', last_seen=timezone.now() - timedelta(days=2))
		self.rename('New Name')

		renames, states = self.rename_status()
		self.assertEqual(renames[0]['old_name'], 'Old Name')
		self.assertEqual(renames[0]['new_name'], 'New Name')
		# MAIN is not a branch POS; BranchC has no copy yet but is a branch that is offline.
		self.assertEqual(states, {'BranchA': 'waiting', 'BranchB': 'offline', 'BranchC': 'offline'})
		self.assertEqual(renames[0]['updated_count'], 0)

	def test_branch_snapshot_with_new_name_marks_that_branch_updated(self):
		self.rename('New Name')
		self.snapshot('Old Name')
		self.assertEqual(self.rename_status()[1]['BranchA'], 'offline')

		self.snapshot('New Name')

		renames, states = self.rename_status()
		self.assertEqual(states, {'BranchA': 'updated', 'BranchB': 'offline'})
		self.assertEqual(renames[0]['updated_count'], 1)
		self.assertIsNotNone(renames[0]['branches'][0]['confirmed_at'])

	def test_main_publish_of_a_branch_row_does_not_confirm_that_branch(self):
		self.rename('New Name')
		# The Main PC republishes branch rows it got from the website inbox.
		self.client.post(
			'/api/products/publish/',
			data=json.dumps({'products': [{
				'branch': 'BranchB', 'product_id': 501, 'product_name': 'New Name', 'available_quantity': 4,
			}]}),
			content_type='application/json',
		)

		self.assertEqual(ProductCatalog.objects.get(branch='BranchB', product_id=501).pending_product_name, 'New Name')
		self.assertEqual(self.rename_status()[1]['BranchB'], 'offline')

	def test_a_newer_rename_replaces_the_older_one(self):
		self.rename('First Name')
		self.rename('Second Name')

		renames = self.client.get('/api/products/renames/').json()['renames']
		self.assertEqual([item['new_name'] for item in renames], ['Second Name', 'First Name'])
		self.assertEqual({item['state'] for item in renames[1]['branches']}, {'replaced'})
		self.assertEqual(renames[1]['old_name'], 'Old Name')
		self.assertEqual(renames[0]['old_name'], 'First Name')

	def test_recent_renames_for_notifications_skip_old_and_replaced_ones(self):
		self.rename('First Name')
		self.rename('Second Name')
		ProductCatalog.objects.create(branch='BranchA', product_id=502, product_name='Other Old', available_quantity=1)
		self.rename('Other New', product_id=502)
		ProductRename.objects.filter(new_name='Other New').update(renamed_at=timezone.now() - timedelta(days=4))

		renames = self.client.get('/api/products/renames/?recent=1').json()['renames']
		self.assertEqual([item['new_name'] for item in renames], ['Second Name'])

	def test_pages_with_the_api_meter_load_rename_notifications(self):
		response = self.client.get('/stock/')
		self.assertContains(response, 'rename_notifications.js')
		self.assertContains(response, 'API received today')

	def test_renamed_products_page_lists_previous_and_current_names(self):
		page = self.client.get('/products/renamed/')
		self.assertContains(page, 'Renamed products')
		self.assertContains(page, 'Popup settings')
		self.assertContains(page, 'rename_notifications.js')

		self.rename('New Name')
		# A branch POS later renames it itself; the page shows the name the web has now.
		self.snapshot('New Name')
		self.snapshot('Renamed In Quantum')
		renames = self.client.get('/api/products/renames/?all=1').json()['renames']
		self.assertEqual(renames[0]['old_name'], 'Old Name')
		self.assertEqual(renames[0]['new_name'], 'New Name')
		self.assertEqual(renames[0]['current_name'], 'Renamed In Quantum')
		self.assertFalse(renames[0]['deleted'])

	def test_popup_days_setting_limits_recent_renames(self):
		self.rename('New Name')
		ProductRename.objects.update(renamed_at=timezone.now() - timedelta(days=5))

		self.assertEqual(self.client.get('/api/products/renames/?recent=1').json()['renames'], [])
		self.assertEqual(len(self.client.get('/api/products/renames/?recent=1&days=7').json()['renames']), 1)
		# Out-of-range and invalid values fall back safely.
		self.assertEqual(len(self.client.get('/api/products/renames/?recent=1&days=99').json()['renames']), 1)
		self.assertEqual(self.client.get('/api/products/renames/?recent=1&days=x').status_code, 200)

	def branch_tracking(self, branch, action):
		return self.client.post(
			'/api/products/renames/branches/',
			data=json.dumps({'branch': branch, 'action': action}),
			content_type='application/json',
		)

	def test_removed_branch_is_left_out_of_renames_and_can_be_added_back(self):
		BranchHeartbeat.objects.create(branch='OLDBRANCH', last_seen=timezone.now() - timedelta(days=30))
		self.rename('New Name')
		self.assertIn('OLDBRANCH', self.rename_status()[1])

		response = self.branch_tracking('oldbranch', 'remove')
		self.assertEqual(response.status_code, 200)
		self.assertIn('oldbranch', [item['branch'] for item in response.json()['removed_branches']])
		# Removing twice is harmless.
		self.assertEqual(self.branch_tracking('OLDBRANCH', 'remove').status_code, 200)
		self.assertEqual(RenameIgnoredBranch.objects.filter(branch__iexact='OLDBRANCH').count(), 1)

		renames, states = self.rename_status()
		self.assertNotIn('OLDBRANCH', states)
		self.assertEqual(renames[0]['branch_count'], 2)
		recent = self.client.get('/api/products/renames/?recent=1').json()['renames']
		self.assertNotIn('OLDBRANCH', [item['branch'] for item in recent[0]['branches']])
		# New renames skip it too.
		self.rename('Newer Name')
		self.assertFalse(ProductRenameBranch.objects.filter(rename__new_name='Newer Name', branch='OLDBRANCH').exists())
		# Nothing else about the branch changes.
		self.assertTrue(BranchHeartbeat.objects.filter(branch='OLDBRANCH').exists())

		self.assertEqual(self.branch_tracking('OLDBRANCH', 'restore').status_code, 200)
		self.assertFalse(RenameIgnoredBranch.objects.filter(branch__iexact='OLDBRANCH').exists())
		renames = self.client.get('/api/products/renames/?product_id=501').json()['renames']
		self.assertIn('OLDBRANCH', [item['branch'] for item in renames[1]['branches']])

	def test_branch_tracking_rejects_bad_requests(self):
		self.assertEqual(self.branch_tracking('', 'remove').status_code, 400)
		self.assertEqual(self.branch_tracking('OLDBRANCH', 'delete').status_code, 400)
		self.client.logout()
		self.assertEqual(self.branch_tracking('OLDBRANCH', 'remove').status_code, 302)
		self.assertFalse(RenameIgnoredBranch.objects.filter(branch__iexact='OLDBRANCH').exists())

	def test_old_and_test_branches_are_removed_from_renames(self):
		self.assertEqual(sorted(RenameIgnoredBranch.objects.values_list('branch', flat=True)), ['CROSSCOUNTRY', 'LAXDOM TEST', 'TEST'])
		for branch in ['CROSSCOUNTRY', 'LAXDOM TEST', 'TEST', 'CROSS COUNTRY']:
			BranchHeartbeat.objects.create(branch=branch, last_seen=timezone.now())
		self.rename('New Name')
		states = self.rename_status()[1]
		self.assertNotIn('CROSSCOUNTRY', states)
		self.assertNotIn('LAXDOM TEST', states)
		self.assertNotIn('TEST', states)
		self.assertIn('CROSS COUNTRY', states)

	def test_test_branches_migration_removes_them(self):
		from django.apps import apps
		TEST_BRANCH_MIGRATION.remove_test_branches(apps, None)
		TEST_BRANCH_MIGRATION.remove_test_branches(apps, None)
		self.assertEqual(
			sorted(RenameIgnoredBranch.objects.values_list('branch', flat=True)),
			['BranchA', 'CROSSCOUNTRY', 'LAXDOM TEST', 'Pangoline', 'TASHINGA', 'TEST'],
		)
		TEST_BRANCH_MIGRATION.add_test_branches_back(apps, None)
		self.assertFalse(RenameIgnoredBranch.objects.filter(branch='BranchA').exists())

	def test_mini_market_returns_move_to_the_sale_day(self):
		from datetime import datetime, timedelta, timezone as utc_zone
		from django.apps import apps
		done = datetime(2026, 11, 18, 5, 39, tzinfo=utc_zone.utc)
		for deletion_id, invoice, branch in [('mm1', '1050573', 'Mini Market'), ('mm2', '1050423', 'MINI MARKET'), ('other', '1050573', 'RUJEKO B'), ('mm3', '999', 'Mini Market')]:
			DeletionRecord.objects.create(deletion_id=deletion_id, invoice=invoice, branch=branch, status='processed', confirmation_timestamp=done)
		DeletionRecord.objects.update(timestamp=done)
		MINI_MARKET_RETURNS_MIGRATION.move_to_sale_day(apps, None)
		moved = done - timedelta(days=1)
		for deletion_id in ['mm1', 'mm2']:
			record = DeletionRecord.objects.get(pk=deletion_id)
			self.assertEqual((record.timestamp, record.confirmation_timestamp), (moved, moved))
		for deletion_id in ['other', 'mm3']:
			self.assertEqual(DeletionRecord.objects.get(pk=deletion_id).confirmation_timestamp, done)
		MINI_MARKET_RETURNS_MIGRATION.move_to_sale_day(apps, None)
		self.assertEqual(DeletionRecord.objects.get(pk='mm1').confirmation_timestamp, moved)
		MINI_MARKET_RETURNS_MIGRATION.move_back_to_return_day(apps, None)
		self.assertEqual(DeletionRecord.objects.get(pk='mm1').confirmation_timestamp, done)

	def test_removed_branch_is_left_out_of_deletions(self):
		password = 'ProductRenamePass4182!'
		ProductDeletionRequest.objects.create(branch='BranchA', product_id=777, product_name='Old Test', requested_by='x')
		ProductDeletionRequest.objects.create(branch='BranchB', product_id=777, product_name='Old Test', requested_by='x', status='completed')
		self.assertEqual(self.branch_tracking('brancha', 'remove').status_code, 200)

		branches = [item['branch'] for item in self.client.get('/api/products/deleted/').json()['products']]
		self.assertEqual(branches, ['BranchB'])

		response = self.client.post(
			'/api/products/delete/',
			data=json.dumps({'branch': 'BranchB', 'product_id': 501, 'password': password}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['branches'], ['BranchB'])

		DeletedProductSighting.objects.create(branch='BranchA', product_id=501, product_name='Old Name', last_seen=timezone.now())
		self.assertEqual(self.client.get('/api/products/deleted/').json()['still_active'], [])

	def force(self, rename_id, **extra):
		return self.client.post(
			'/api/products/renames/force/',
			data=json.dumps({'rename_id': rename_id, **extra}),
			content_type='application/json',
		)

	def test_force_update_resends_the_name_without_marking_it_done(self):
		self.rename('New Name')
		self.snapshot('New Name')  # BranchA reports it; BranchB never does
		rename = ProductRename.objects.get()
		ProductCatalog.objects.filter(branch='BranchB', product_id=501).update(product_name='Old Name', pending_product_name='')
		before = ProductCatalog.objects.get(branch='BranchB', product_id=501).updated_at

		response = self.force(rename.id)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['branches'], ['BranchB'])
		states = {item['branch']: (item['state'], item['forced_by']) for item in response.json()['renames'][0]['branches']}
		self.assertEqual(states['BranchA'], ('updated', ''))
		self.assertEqual(states['BranchB'][1], 'product-rename-admin')
		self.assertNotEqual(states['BranchB'][0], 'updated')
		branch_b = ProductCatalog.objects.get(branch='BranchB', product_id=501)
		self.assertEqual(branch_b.product_name, 'New Name')
		self.assertEqual(branch_b.pending_product_name, 'New Name')
		self.assertGreater(branch_b.updated_at, before)
		# The branch picks the name up from the shared catalog on its next sync...
		feed = self.client.get('/api/products/shared/', {'since': timezone.now().isoformat()}).json()['products']
		self.assertEqual([(item['product_id'], item['product_name']) for item in feed], [(501, 'New Name')])
		# ...and shows Updated only once its POS reports it.
		self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchB', 'products': [{'product_id': 501, 'product_name': 'New Name', 'available_quantity': 4}]}),
			content_type='application/json',
		)
		self.assertEqual(self.rename_status()[1]['BranchB'], 'updated')
		self.assertEqual(self.force(rename.id).json()['branches'], [])

	def test_shared_catalog_does_not_trust_a_fast_branch_clock(self):
		self.rename('New Name')
		# The branch PC runs an hour fast, so its last check claims to be in the future.
		fast_clock = (timezone.now() + timedelta(hours=1)).isoformat()
		feed = self.client.get('/api/products/shared/', {'since': fast_clock}).json()['products']
		self.assertEqual([(item['product_id'], item['product_name']) for item in feed], [(501, 'New Name')])
		# Older changes are not sent again.
		ProductCatalog.objects.update(updated_at=timezone.now() - timedelta(hours=1))
		self.assertEqual(self.client.get('/api/products/shared/', {'since': fast_clock}).json()['products'], [])

	def test_force_update_only_for_the_latest_rename(self):
		self.rename('New Name')
		self.rename('Newer Name')
		old = ProductRename.objects.get(new_name='New Name')
		self.assertEqual(self.force(old.id).status_code, 409)
		self.assertEqual(self.force(999999).status_code, 404)
		self.assertEqual(self.force(0).status_code, 404)

	def test_branch_without_the_product_at_rename_time_confirms_when_it_reports_it(self):
		BranchHeartbeat.objects.create(branch='BranchC', last_seen=timezone.now())
		self.rename('New Name')
		self.assertEqual(self.rename_status()[1]['BranchC'], 'waiting')
		self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchC', 'products': [{'product_id': 501, 'product_name': 'new  name', 'available_quantity': 2}]}),
			content_type='application/json',
		)
		self.assertEqual(self.rename_status()[1]['BranchC'], 'updated')

	def test_branch_reporting_the_old_name_stays_waiting(self):
		BranchHeartbeat.objects.create(branch='BranchC', last_seen=timezone.now())
		self.rename('New Name')
		self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchC', 'products': [{'product_id': 501, 'product_name': 'Old Name', 'available_quantity': 2}]}),
			content_type='application/json',
		)
		self.assertEqual(self.rename_status()[1]['BranchC'], 'waiting')

	def test_main_catalog_publish_with_old_name_does_not_undo_rename(self):
		self.rename('New Name')

		response = self.client.post(
			'/api/products/publish/',
			data=json.dumps({'products': [{
				'branch': 'BranchB', 'product_id': 501, 'product_name': 'Old Name', 'available_quantity': 4,
			}]}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchB', product_id=501).product_name, 'New Name')

	def publish_main(self, name, quantity=4):
		return self.client.post(
			'/api/products/publish/',
			data=json.dumps({'products': [{
				'branch': 'MAIN', 'product_id': 501, 'product_name': name, 'available_quantity': quantity,
			}]}),
			content_type='application/json',
		)

	def shared_name(self, since=None):
		url = '/api/products/shared/' + (f'?since={since}' if since else '')
		products = self.client.get(url).json()['products']
		return [item['product_name'] for item in products if item['product_id'] == 501]

	def test_main_pos_publishing_its_old_name_does_not_undo_rename(self):
		self.rename('New Name')

		# The Main POS never pulls renames; it keeps publishing its own name,
		# e.g. after every sale or stock change at main.
		self.assertEqual(self.publish_main('Old Name').status_code, 200)
		self.assertEqual(self.publish_main('Old Name', quantity=3).status_code, 200)

		self.assertEqual(ProductCatalog.objects.get(branch='MAIN', product_id=501).product_name, 'New Name')
		self.assertEqual(self.shared_name(), ['New Name'])

	def test_offline_branch_gets_the_new_name_when_it_comes_back(self):
		before_rename = (timezone.now() - timedelta(minutes=5)).isoformat()
		self.rename('New Name')
		self.publish_main('Old Name', quantity=2)
		# BranchA synced the rename; BranchB was offline the whole time.
		self.snapshot('New Name')

		# BranchB reconnects and asks for everything changed since it went offline.
		self.assertEqual(self.shared_name(since=before_rename.replace('+', '%2B')), ['New Name'])
		# ...and a restarted branch app (full download) gets it too.
		self.assertEqual(self.shared_name(), ['New Name'])
		branch_b = ProductCatalog.objects.get(branch='BranchB', product_id=501)
		self.assertEqual(branch_b.pending_product_name, 'New Name')

	def test_shared_feed_prefers_a_pending_rename_over_a_reverted_main_row(self):
		# State left by renames made before this fix: MAIN row reverted by a Main POS publish.
		ProductCatalog.objects.filter(product_id=501).exclude(branch='MAIN').update(product_name='New Name', pending_product_name='New Name')

		self.assertEqual(self.shared_name(), ['New Name'])

	def test_rename_rejects_blank_names_and_deleted_products(self):
		self.assertEqual(self.rename('   ').status_code, 400)
		self.assertEqual(self.rename('x' * 251).status_code, 400)
		self.assertEqual(self.rename('New Name', product_id=999999).status_code, 404)
		ProductDeletionRequest.objects.create(branch='BranchA', product_id=501, product_name='Old Name', status='completed')
		self.assertEqual(self.rename('New Name').status_code, 409)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=501).product_name, 'Old Name')


class DeletedProductStillActiveTests(TestCase):
	def setUp(self):
		self.admin = get_user_model().objects.create_superuser(username='still-active-admin', password='StillActivePass4182!')
		self.client.force_login(self.admin)
		ProductDeletionRequest.objects.create(
			branch='BranchA', product_id=601, product_name='Ghost Product', status='completed',
			product_code='602', barcode='6006', selling_price='3.50', tax_rate='15.00',
		)

	def snapshot(self, branch, quantity=7):
		return self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': branch, 'products': [{
				'product_id': 601, 'product_name': 'Ghost Product', 'available_quantity': quantity,
			}]}),
			content_type='application/json',
		)

	def still_active(self):
		return self.client.get('/api/products/deleted/').json()['still_active']

	def test_snapshot_records_where_a_deleted_product_is_still_active(self):
		self.assertEqual(self.snapshot('BranchB').status_code, 200)
		self.assertEqual(self.snapshot('BranchB', quantity=5).status_code, 200)

		self.assertFalse(ProductCatalog.objects.filter(product_id=601).exists())
		active = self.still_active()
		self.assertEqual(len(active), 1)
		self.assertEqual(active[0]['product_id'], 601)
		self.assertEqual([item['branch'] for item in active[0]['branches']], ['BranchB'])
		self.assertEqual(active[0]['branches'][0]['available_quantity'], '5')
		# Queued again automatically - nobody has to press "Delete at these branches".
		self.assertTrue(active[0]['branches'][0]['deletion_pending'])
		self.assertTrue(active[0]['branches'][0]['auto_sync'])
		auto = ProductDeletionRequest.objects.get(branch='BranchB', product_id=601)
		self.assertEqual(auto.status, 'pending')
		self.assertEqual(auto.requested_by, 'auto-sync')
		self.assertEqual(auto.product_code, '602')
		self.assertEqual(ProductDeletionRequest.objects.filter(branch='BranchB').count(), 1)

	def test_main_snapshot_is_not_recorded(self):
		self.snapshot('MAIN')

		self.assertEqual(self.still_active(), [])

	def fail_auto_deletion(self, branch):
		deletion = ProductDeletionRequest.objects.get(branch=branch, product_id=601, status='pending')
		return self.client.post(
			'/api/products/delete/complete/',
			data=json.dumps({'request_id': deletion.pk, 'branch': branch, 'success': False, 'error': 'POS database locked'}),
			content_type='application/json',
		)

	def test_delete_again_requires_password_and_retries_only_failed_branches(self):
		self.snapshot('BranchB')
		self.snapshot('BranchC')
		self.fail_auto_deletion('BranchB')

		branch_b = next(item for item in self.still_active()[0]['branches'] if item['branch'] == 'BranchB')
		self.assertTrue(branch_b['deletion_failed'])
		self.assertEqual(branch_b['error'], 'POS database locked')

		wrong = self.client.post(
			'/api/products/deleted/delete-again/',
			data=json.dumps({'product_id': 601, 'password': 'wrong'}),
			content_type='application/json',
		)
		self.assertEqual(wrong.status_code, 403)

		response = self.client.post(
			'/api/products/deleted/delete-again/',
			data=json.dumps({'product_id': 601, 'password': 'StillActivePass4182!'}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['branches'], ['BranchB'])
		queued = ProductDeletionRequest.objects.filter(branch='BranchB', product_id=601, status='pending').get()
		self.assertEqual(queued.requested_by, 'still-active-admin')
		self.assertEqual(queued.product_code, '602')
		sync = self.client.get('/api/branch-sync/?branch=BranchB').json()
		self.assertEqual([item['product_id'] for item in sync['pending_product_deletions']], [601])
		self.assertTrue(all(branch['deletion_pending'] for branch in self.still_active()[0]['branches']))

	def test_failed_branch_is_not_retried_automatically(self):
		self.snapshot('BranchB')
		self.fail_auto_deletion('BranchB')

		self.snapshot('BranchB')

		self.assertFalse(ProductDeletionRequest.objects.filter(branch='BranchB', status='pending').exists())

	def test_branch_still_reporting_after_completion_is_retried_after_cooldown(self):
		self.snapshot('BranchB')
		deletion = ProductDeletionRequest.objects.get(branch='BranchB', product_id=601, status='pending')
		self.client.post(
			'/api/products/delete/complete/',
			data=json.dumps({'request_id': deletion.pk, 'branch': 'BranchB', 'success': True}),
			content_type='application/json',
		)

		# A snapshot taken before the POS applied it: no immediate duplicate.
		self.snapshot('BranchB')
		self.assertFalse(ProductDeletionRequest.objects.filter(branch='BranchB', status='pending').exists())

		# Still active 30+ minutes later: send the deletion again.
		ProductDeletionRequest.objects.filter(pk=deletion.pk).update(updated_at=timezone.now() - timedelta(minutes=31))
		self.snapshot('BranchB')
		self.assertEqual(ProductDeletionRequest.objects.filter(branch='BranchB', status='pending').count(), 1)

	def test_automatic_retries_stop_after_three_and_ask_for_a_person(self):
		for attempt in range(4):
			self.snapshot('BranchB')
			deletion = ProductDeletionRequest.objects.filter(branch='BranchB', product_id=601, status='pending').first()
			if deletion is None:
				break
			self.client.post(
				'/api/products/delete/complete/',
				data=json.dumps({'request_id': deletion.pk, 'branch': 'BranchB', 'success': True}),
				content_type='application/json',
			)
			ProductDeletionRequest.objects.filter(pk=deletion.pk).update(updated_at=timezone.now() - timedelta(minutes=31))

		self.snapshot('BranchB')

		self.assertEqual(ProductDeletionRequest.objects.filter(branch='BranchB', requested_by='auto-sync').count(), 3)
		self.assertFalse(ProductDeletionRequest.objects.filter(branch='BranchB', status='pending').exists())
		self.assertTrue(self.still_active()[0]['branches'][0]['auto_gave_up'])

	def test_branch_with_running_stock_transfer_waits(self):
		StockTransfer.objects.create(transfer_id='busy-601', branch='BranchB', product_id=601, quantity=1, status='pending')

		self.snapshot('BranchB')

		self.assertFalse(ProductDeletionRequest.objects.filter(branch='BranchB').exists())

	def test_deleted_page_catches_up_older_sightings(self):
		# Recorded before automatic re-deletion existed.
		DeletedProductSighting.objects.create(branch='BranchD', product_id=601, product_name='Ghost Product', available_quantity=3, last_seen=timezone.now())
		cache.clear()

		active = self.still_active()

		self.assertEqual(ProductDeletionRequest.objects.get(branch='BranchD', product_id=601).requested_by, 'auto-sync')
		self.assertTrue(active[0]['branches'][0]['deletion_pending'])

	def test_restored_product_is_not_deleted_again(self):
		self.client.post('/api/products/restore/', data=json.dumps({'product_id': 601}), content_type='application/json')

		self.snapshot('BranchB')

		self.assertFalse(ProductDeletionRequest.objects.filter(branch='BranchB', status='pending').exists())

	def test_branch_completing_the_deletion_clears_it(self):
		self.snapshot('BranchB')
		deletion = ProductDeletionRequest.objects.create(branch='BranchB', product_id=601, product_name='Ghost Product')

		complete = self.client.post(
			'/api/products/delete/complete/',
			data=json.dumps({'request_id': deletion.pk, 'branch': 'BranchB', 'success': True}),
			content_type='application/json',
		)

		self.assertEqual(complete.status_code, 200)
		self.assertEqual(self.still_active(), [])

	def test_restore_clears_it_and_the_branch_snapshot_shows_the_product_again(self):
		self.snapshot('BranchB')

		restore = self.client.post(
			'/api/products/restore/',
			data=json.dumps({'product_id': 601}),
			content_type='application/json',
		)

		self.assertEqual(restore.status_code, 202)
		self.assertFalse(DeletedProductSighting.objects.exists())
		self.assertEqual(self.still_active(), [])
		self.snapshot('BranchB')
		self.assertFalse(DeletedProductSighting.objects.exists())

	def test_deleted_products_page_has_still_active_panel(self):
		page = self.client.get('/products/deleted/')

		self.assertContains(page, 'Still on branch POS')
		self.assertContains(page, 'Delete at these branches')
		self.assertContains(page, 'Search deleted products')
		self.assertContains(page, 'Deleting automatically')


class StockTransferTests(TestCase):
	def setUp(self):
		cache.clear()  # stock summaries are cached between requests
		self.admin = get_user_model().objects.create_superuser(
			username='transfer-admin', password='TransferPass4182!'
		)
		self.client.force_login(self.admin)
		MainStockBalance.objects.create(product_id=999, product_name='Test Product', quantity=10)

	def test_sign_out_works_from_each_page_with_csrf_enforced(self):
		client = self.client_class(enforce_csrf_checks=True)
		for page in ('/', '/stock/', '/stock/product-matrix/', '/history/', '/stock/movements/history/', '/stock/movement-adjustments/', '/users/'):
			client.force_login(self.admin)
			page_response = client.get(page)
			self.assertEqual(page_response.status_code, 200, page)
			logout_form = re.search(
				r'<form[^>]*action="/logout/"[^>]*>(.*?)</form>',
				page_response.content.decode(),
				re.DOTALL,
			)
			self.assertIsNotNone(logout_form, page)
			csrf_token = re.search(
				r'name="csrfmiddlewaretoken" value="([^"]+)"',
				logout_form.group(1),
			)
			self.assertIsNotNone(csrf_token, page)
			logout_response = client.post('/logout/', {'csrfmiddlewaretoken': csrf_token.group(1)})
			self.assertRedirects(logout_response, '/login/', fetch_redirect_response=False)

	def test_product_stock_matrix_shows_only_online_branches_and_confirmed_quantities(self):
		ProductCatalog.objects.create(
			branch='MAIN', product_id=4100, product_name='Main catalog product',
		)
		ProductCatalog.objects.create(
			branch='BranchA', product_id=4100, product_name='Branch product',
			available_quantity=12, branch_confirmed=True,
		)
		ProductCatalog.objects.create(
			branch='BranchA', product_id=4200, product_name='Pending product',
			available_quantity=50, branch_confirmed=False,
		)
		ProductCatalog.objects.create(
			branch='BranchA', product_id=4300, product_name='Deleting product',
			available_quantity=8, branch_confirmed=True,
		)
		ProductDeletionRequest.objects.create(
			branch='BranchA', product_id=4300, product_name='Deleting product',
			status='pending',
		)
		BranchHeartbeat.objects.create(branch='BranchA', last_seen=timezone.now())
		BranchHeartbeat.objects.create(
			branch='OfflineBranch', last_seen=timezone.now() - timedelta(hours=1),
		)

		page = self.client.get('/stock/product-matrix/')
		self.assertEqual(page.status_code, 200)
		self.assertContains(page, 'Branch stock matrix')
		self.assertContains(page, '/api/stock/product-matrix/')
		self.assertContains(page, 'Submit stock updates')
		self.assertContains(page, '<option value="" selected>Select update type</option>', html=True)
		self.assertContains(page, 'Stocktake — replace current quantity')

		response = self.client.get('/api/stock/product-matrix/')
		self.assertEqual(response.status_code, 200)
		data = response.json()
		branch_by_name = {branch['name']: branch for branch in data['branches']}
		self.assertTrue(branch_by_name['BranchA']['online'])
		self.assertNotIn('OfflineBranch', branch_by_name)
		product_by_id = {product['product_id']: product for product in data['products']}
		self.assertEqual(product_by_id[4100]['product_name'], 'Main catalog product')
		self.assertEqual(product_by_id[4100]['quantities']['brancha'], '12')
		self.assertNotIn('offlinebranch', product_by_id[4100]['quantities'])
		self.assertNotIn(4200, product_by_id)
		self.assertNotIn(4300, product_by_id)

	def test_stock_summary_ajax_returns_removals_for_pending_and_completed_deletions(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=4400, product_name='Deleting product',
			available_quantity=8, branch_confirmed=True,
		)
		deletion = ProductDeletionRequest.objects.create(
			branch='BranchA', product_id=4400, product_name='Deleting product',
			status='pending',
		)

		pending_response = self.client.get('/api/stock/summary/?branch=BranchA')
		self.assertEqual(pending_response.status_code, 200)
		self.assertNotIn(4400, [item['product_id'] for item in pending_response.json()['products']])

		deletion.status = 'completed'
		deletion.save(update_fields=['status', 'updated_at'])
		ProductCatalog.objects.filter(branch='BranchA', product_id=4400).delete()
		since = (timezone.now() - timedelta(minutes=1)).isoformat()
		response = self.client.get('/api/stock/summary/', {'branch': 'BranchA', 'since': since})
		self.assertEqual(response.status_code, 200)
		self.assertIn(4400, response.json()['removed_product_ids'])

	def test_product_stock_matrix_api_requires_login(self):
		self.client.logout()
		response = self.client.get('/api/stock/product-matrix/')
		self.assertEqual(response.status_code, 302)

	def test_branch_matrix_submits_stocktakes_and_additions_as_one_batch(self):
		BranchHeartbeat.objects.create(branch='BranchA', last_seen=timezone.now())
		BranchHeartbeat.objects.create(branch='BranchB', last_seen=timezone.now())
		ProductCatalog.objects.create(
			branch='BranchA', product_id=2401, product_name='Counted product', available_quantity=12,
		)
		ProductCatalog.objects.create(
			branch='BranchB', product_id=2402, product_name='New stock product', available_quantity=5,
		)
		main_balance = MainStockBalance.objects.get(product_id=999).quantity
		no_reference = self.client.post('/api/stock/branch/updates/', data=json.dumps({'updates': [{
			'branch': 'BranchA', 'product_id': 2401, 'product_name': 'Counted product', 'mode': 'stocktake', 'quantity': '8',
		}]}), content_type='application/json')
		self.assertEqual(no_reference.status_code, 400)
		self.assertFalse(StockTransfer.objects.exists())

		response = self.client.post(
			'/api/stock/branch/updates/',
			data=json.dumps({
				'reference': 'Monthly count',
				'updates': [
					{
						'branch': 'BranchA', 'product_id': 2401, 'product_name': 'Counted product',
						'mode': 'stocktake', 'quantity': '8',
					},
					{
						'branch': 'BranchB', 'product_id': 2402, 'product_name': 'New stock product',
						'mode': 'add', 'quantity': '3',
					},
				],
			}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['queued'], 2)
		self.assertEqual(response.json()['status'], 'accepted')
		transfers = {
			(transfer.branch, transfer.product_id): transfer
			for transfer in StockTransfer.objects.order_by('product_id')
		}
		stocktake = transfers[('BranchA', 2401)]
		self.assertEqual(stocktake.quantity, 8)
		self.assertEqual(stocktake.target_quantity, 8)
		addition = transfers[('BranchB', 2402)]
		self.assertEqual(addition.quantity, 3)
		self.assertIsNone(addition.target_quantity)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchB', product_id=2402).available_quantity, 5)
		self.assertEqual(MainStockBalance.objects.get(product_id=999).quantity, main_balance)

	def test_branch_matrix_batch_rejects_offline_branch_without_partial_updates(self):
		BranchHeartbeat.objects.create(
			branch='OfflineBranch',
			last_seen=timezone.now() - timedelta(hours=1),
		)
		ProductCatalog.objects.create(
			branch='OfflineBranch', product_id=2403, product_name='Offline product',
		)

		response = self.client.post(
			'/api/stock/branch/updates/',
			data=json.dumps({
				'updates': [{
					'branch': 'OfflineBranch', 'product_id': 2403, 'product_name': 'Offline product',
					'mode': 'stocktake', 'quantity': '0',
				}],
			}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 409)
		self.assertIn('offline', response.json()['message'])
		self.assertFalse(StockTransfer.objects.exists())

	@override_settings(WHATSAPP_STOCK_API_TOKEN='test-whatsapp-token', WHATSAPP_STOCK_TIME_ZONE='UTC')
	def test_whatsapp_stock_lookup_requires_token_and_filters_transfers_by_branch(self):
		StockTransfer.objects.create(
			transfer_id='WA_BRANCH_A', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=4, status='completed',
			completed_at=timezone.now() - timedelta(days=1),
		)
		StockTransfer.objects.create(
			transfer_id='WA_BRANCH_B', branch='BranchB', product_id=999,
			product_name='Other Product', quantity=2, status='pending',
		)
		StockTransfer.objects.create(
			transfer_id='WA_YESTERDAY', branch='BranchA', product_id=999,
			product_name='Yesterday Product', quantity=8, status='completed',
			completed_at=timezone.now(),
		)
		StockTransfer.objects.filter(pk='WA_YESTERDAY').update(created_at=timezone.now() - timedelta(days=1))
		StockTransfer.objects.create(
			transfer_id='WA_PENDING', branch='BranchA', product_id=999,
			product_name='Pending Product', quantity=9, status='pending',
		)
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_TODAY', branch='BranchA', product_id=999,
			product_name='Stock correction', quantity=3, status='completed',
		)

		unauthorized = self.client.get('/api/whatsapp/stock/?branch=BranchA')
		self.assertEqual(unauthorized.status_code, 403)

		response = self.client.get(
			'/api/whatsapp/stock/?branch=brancha',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(response.status_code, 200)
		self.assertCountEqual(
			[row['transfer_id'] for row in response.json()['transfers']],
			['WA_BRANCH_A', 'WA_PENDING'],
		)
		self.assertEqual(response.json()['date'], timezone.localdate().isoformat())
		self.assertIn('sent_at', response.json()['transfers'][0])
		self.assertNotIn('received_at', response.json()['transfers'][0])

		yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
		historical = self.client.get(
			f'/api/whatsapp/stock/?branch=BranchA&date={yesterday}',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(historical.status_code, 200)
		self.assertEqual(historical.json()['date'], yesterday)
		self.assertEqual([row['transfer_id'] for row in historical.json()['transfers']], ['WA_YESTERDAY'])

		invalid_date = self.client.get(
			'/api/whatsapp/stock/?branch=BranchA&date=not-a-date',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(invalid_date.status_code, 400)

	@override_settings(WHATSAPP_STOCK_API_TOKEN='test-whatsapp-token', WHATSAPP_STOCK_TIME_ZONE='UTC')
	def test_whatsapp_stock_lookup_returns_received_movements_for_branch_and_date(self):
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Received Product',
			movement_type='received', quantity=6, source='POS receiving',
		)
		yesterday_receipt = StockMovement.objects.create(
			branch='BranchA', product_id=1000, product_name='Yesterday Receipt',
			movement_type='received', quantity=8, source='POS receiving',
		)
		StockMovement.objects.filter(pk=yesterday_receipt.pk).update(
			created_at=timezone.now() - timedelta(days=1),
		)
		StockMovement.objects.create(
			branch='BranchB', product_id=1001, product_name='Other Branch Receipt',
			movement_type='received', quantity=10, source='POS receiving',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1002, product_name='Sold Product',
			movement_type='sold', quantity=2, source='POS sale',
		)

		response = self.client.get(
			'/api/whatsapp/stock/?action=received&branch=brancha',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['date'], timezone.localdate().isoformat())
		self.assertEqual(
			[row['product_name'] for row in response.json()['receipts']],
			['Received Product'],
		)
		self.assertEqual(response.json()['receipts'][0]['quantity'], '6')
		self.assertIn('received_at', response.json()['receipts'][0])

		yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
		historical = self.client.get(
			f'/api/whatsapp/stock/?action=received&branch=BranchA&date={yesterday}',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(historical.status_code, 200)
		self.assertEqual(
			[row['product_name'] for row in historical.json()['receipts']],
			['Yesterday Receipt'],
		)

	@override_settings(WHATSAPP_STOCK_API_TOKEN='test-whatsapp-token', WHATSAPP_STOCK_TIME_ZONE='UTC')
	def test_whatsapp_received_report_shows_stock_take_correction_and_current_balance(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=1500, product_name='Mistake Product', available_quantity=20)
		StockMovement.objects.create(
			branch='BranchA', product_id=1500, product_name='Mistake Product',
			movement_type='maintained', quantity=0, source='pos_stock_snapshot',
		)
		for _ in range(2):
			StockMovement.objects.create(
				branch='BranchA', product_id=1500, product_name='Mistake Product',
				movement_type='received', quantity=20, source='admin (transfer to BranchA)',
			)
		StockMovement.objects.create(
			branch='BranchA', product_id=1500, product_name='Mistake Product',
			movement_type='stocktake', quantity=20, source='admin (stock take)',
		)

		response = self.client.get(
			'/api/whatsapp/stock/?action=received&branch=BranchA',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(response.status_code, 200)
		payload = response.json()
		self.assertEqual(len(payload['receipts']), 2)
		self.assertEqual(len(payload['adjustments']), 1)
		adjustment = payload['adjustments'][0]
		self.assertEqual((adjustment['from_quantity'], adjustment['to_quantity'], adjustment['change']), ('40', '20', '-20'))
		self.assertEqual(adjustment['adjusted_by'], 'admin')
		self.assertEqual(payload['current_balances'], {'1500': '20'})

	@override_settings(WHATSAPP_STOCK_API_TOKEN='test-whatsapp-token', WHATSAPP_STOCK_TIME_ZONE='UTC')
	def test_whatsapp_received_report_shows_stock_take_without_receipt(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=4607, product_name='DELTA PET 440ML', available_quantity=22)
		StockMovement.objects.create(
			branch='BranchA', product_id=4607, product_name='DELTA PET 440ML',
			movement_type='maintained', quantity=69, source='pos_stock_snapshot',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=4607, product_name='DELTA PET 440ML',
			movement_type='sold', quantity=1, source='Sold',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=4607, product_name='DELTA PET 440ML',
			movement_type='stocktake', quantity=31, source='Anesu (stock take)',
		)

		payload = self.client.get(
			'/api/whatsapp/stock/?action=received&branch=BranchA',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		).json()
		self.assertEqual(payload['receipts'], [])
		self.assertEqual(len(payload['adjustments']), 1)
		adjustment = payload['adjustments'][0]
		self.assertEqual((adjustment['from_quantity'], adjustment['to_quantity'], adjustment['change']), ('68', '31', '-37'))
		self.assertEqual(adjustment['adjusted_by'], 'Anesu')
		self.assertEqual(payload['current_balances'], {'4607': '22'})

	@override_settings(WHATSAPP_STOCK_API_TOKEN='test-whatsapp-token')
	def test_whatsapp_stock_lookup_rejects_unknown_action_and_invalid_date(self):
		unknown_action = self.client.get(
			'/api/whatsapp/stock/?action=unknown&branch=BranchA',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(unknown_action.status_code, 400)

		invalid_date = self.client.get(
			'/api/whatsapp/stock/?action=received&branch=BranchA&date=not-a-date',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)
		self.assertEqual(invalid_date.status_code, 400)

	@override_settings(WHATSAPP_STOCK_API_TOKEN='test-whatsapp-token')
	def test_whatsapp_branch_list_includes_required_branches_and_live_branches(self):
		ProductCatalog.objects.create(branch='Extra Branch', product_id=8101, product_name='Catalog product')
		ProductCatalog.objects.create(branch='sisk', product_id=8102, product_name='SISK product')
		ProductCatalog.objects.create(branch='MAIN', product_id=8103, product_name='Main product')
		StockTransfer.objects.create(
			transfer_id='WA_BRANCH_ONLY',
			branch='Transfer Only Branch',
			product_id=8104,
			product_name='Transfer product',
			quantity=1,
		)

		response = self.client.get(
			'/api/whatsapp/stock/?action=branches',
			HTTP_X_WHATSAPP_TOKEN='test-whatsapp-token',
		)

		self.assertEqual(response.status_code, 200)
		branches = response.json()['branches']
		for branch in (
			'COMPLEX', 'CROSS COUNTRY', 'DZOVANI', 'INVESTMENTS',
			'Mini Market', 'PERFECT', 'RUJEKO B', 'SISK', 'The Place', 'VEES',
			'WEST', 'YEUKAI', 'ZBS', 'Extra Branch', 'Transfer Only Branch',
		):
			with self.subTest(branch=branch):
				self.assertIn(branch, branches)
		self.assertEqual(sum(branch.casefold() == 'sisk' for branch in branches), 1)
		self.assertNotIn('MAIN', branches)

	@override_settings(STORAGES={
		'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
		'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
	})
	def test_bandwidth_page_and_dashboard_link(self):
		self.client.logout()
		self.assertEqual(self.client.get('/bandwidth/').status_code, 302)
		self.client.force_login(self.admin)
		self.assertContains(self.client.get('/'), 'id="api-bandwidth-meter" href="/bandwidth/"')
		page = self.client.get('/bandwidth/')
		self.assertContains(page, 'API data received today')
		self.assertContains(page, 'Daily log')
		self.assertContains(page, 'data-bandwidth-month-log')

	def test_main_stock_update_sets_stock_take_value(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=7,
		)
		response = self.client.post(
			'/api/stock/main/adjust/',
			data=json.dumps({'product_id': 999, 'product_name': 'Test Product', 'quantity': 20, 'branch': 'BranchA', 'reference': 'Monthly count'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['quantity'], '20')
		self.assertEqual(MainStockBalance.objects.get(product_id=999).quantity, 20)
		stock_take = StockTransfer.objects.get()
		self.assertEqual(stock_take.target_quantity, 20)
		self.assertEqual(stock_take.quantity, 20)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 7)
		self.assertFalse(StockMovement.objects.filter(product_id=999, branch='BranchA').exists())
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': stock_take.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 20)
		movement = StockMovement.objects.get(product_id=999, branch='BranchA')
		self.assertEqual(movement.movement_type, 'stocktake')
		self.assertEqual(movement.quantity, 20)
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': stock_take.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		self.assertEqual(StockMovement.objects.filter(product_id=999, branch='BranchA').count(), 1)

	def test_branch_stocktake_all_queues_each_branch_balance_without_changing_main_stock(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=1001, product_name='Two in stock', available_quantity=2)
		ProductCatalog.objects.create(branch='BranchA', product_id=1002, product_name='Out of stock', available_quantity=0)
		ProductCatalog.objects.create(branch='BranchA', product_id=1003, product_name='Already queued', available_quantity=5)
		ProductCatalog.objects.create(branch='BranchA', product_id=1004, product_name='Negative stock', available_quantity=-1)
		ProductCatalog.objects.create(branch='BranchB', product_id=1005, product_name='Other branch', available_quantity=8)
		ProductCatalog.objects.create(branch='BranchA', product_id=1006, product_name='Waiting from earlier', available_quantity=4)
		# The branch is applying this one right now: it is left out.
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BranchA_1003_existing', branch='BranchA', product_id=1003,
			product_name='Already queued', quantity=5, target_quantity=5, claimed_at=timezone.now(),
		)
		# Not picked up by the branch yet: replaced by the new adjustment.
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BranchA_1006_earlier', branch='BranchA', product_id=1006,
			product_name='Waiting from earlier', quantity=9, target_quantity=9,
		)

		response = self.client.post(
			'/api/stock/branch/stocktake-all/',
			data=json.dumps({'branch': 'BranchA', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['queued'], 4)
		self.assertEqual(response.json()['skipped_pending'], 1)
		self.assertEqual(response.json()['replaced'], 1)
		self.assertEqual(response.json()['negative_zeroed'], 1)
		batch_id = response.json()['batch_id']
		queued = StockTransfer.objects.filter(branch='BranchA', transfer_id__startswith=f'STOCKTAKE_BULK_{batch_id}_')
		self.assertEqual(
			list(queued.order_by('product_id').values_list('product_id', 'quantity', 'target_quantity')),
			[(1001, 2, 2), (1002, 0, 0), (1004, 0, 0), (1006, 4, 4)],
		)
		self.assertEqual(StockTransfer.objects.get(transfer_id='STOCKTAKE_BranchA_1006_earlier').status, 'cancelled')
		self.assertEqual(StockTransfer.objects.get(transfer_id='STOCKTAKE_BranchA_1003_existing').status, 'pending')
		self.assertFalse(MainStockBalance.objects.filter(product_id__in=[1001, 1002, 1003, 1004]).exists())
		self.assertFalse(StockMovement.objects.exists())
		progress = self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/')
		self.assertEqual(progress.status_code, 200)
		self.assertEqual(progress.json()['counts']['pending'], 4)
		self.assertEqual(progress.json()['total'], 4)
		# The page finds the running adjustment again after a reload.
		running = self.client.get('/api/stock/branch/stocktake-reports/', {'branch': 'BranchA'}).json()['batches'][0]
		self.assertEqual((running['batch_id'], running['pending'], running['in_progress']), (batch_id, 4, 0))

	def test_movement_adjustment_report_shows_before_and_branch_synced_after_balances(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=5576, product_name='WILLARDS CORNFLAKES 500G',
			available_quantity=12, pos_movement_balance=-6,
		)
		ProductCatalog.objects.create(branch='BranchA', product_id=5577, product_name='Not synced yet', available_quantity=3)
		queued = self.client.post(
			'/api/stock/branch/stocktake-all/',
			data=json.dumps({'branch': 'BranchA', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}),
			content_type='application/json',
		).json()
		batch_id = queued['batch_id']

		completed = self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': f'STOCKTAKE_BULK_{batch_id}_5576', 'branch': 'BranchA', 'success': True,
			'branch_quantity': 12, 'movement_balance': 12,
		}), content_type='application/json')
		self.assertEqual(completed.status_code, 200)

		dates = self.client.get('/api/stock/branch/stocktake-reports/', {'branch': 'brancha'}).json()['batches']
		self.assertEqual(len(dates), 1)
		self.assertEqual(dates[0]['batch_id'], batch_id)
		self.assertEqual((dates[0]['total'], dates[0]['completed']), (2, 1))

		report = {row['product_id']: row for row in self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/').json()['products']}
		cornflakes = report[5576]
		self.assertEqual(
			(cornflakes['before_branch_quantity'], cornflakes['after_branch_quantity'],
			 cornflakes['before_movement_balance'], cornflakes['after_movement_balance']),
			('12', '12', '-6', '12'),
		)
		self.assertEqual(cornflakes['status'], 'completed')
		self.assertEqual((report[5577]['before_branch_quantity'], report[5577]['after_branch_quantity']), ('3', None))
		self.assertEqual(self.client.get('/api/stock/branch/stocktake-reports/').status_code, 400)

	def test_adjust_all_keeps_sales_made_while_it_waited_and_can_fix_older_ones(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=5576, product_name='WILLARDS CORNFLAKES 500G', available_quantity=12)
		batch_id = self.client.post(
			'/api/stock/branch/stocktake-all/',
			data=json.dumps({'branch': 'BranchA', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}),
			content_type='application/json',
		).json()['batch_id']
		claimed = self.client.get('/api/stock/transfers/pending/?branch=BranchA&limit=25&live=1').json()['pending_transfers']
		self.assertEqual(len(claimed), 1)
		self.assertTrue(claimed[0]['live_balance'])
		self.assertIsNone(claimed[0]['repair_of'])

		# 1 was sold while it waited: the branch applies the live 11 and reports it back.
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': f'STOCKTAKE_BULK_{batch_id}_5576', 'branch': 'BranchA', 'success': True,
			'branch_quantity': 11, 'movement_balance': 11,
		}), content_type='application/json')
		product = ProductCatalog.objects.get(branch='BranchA', product_id=5576)
		self.assertEqual((product.available_quantity, product.pos_movement_balance), (11, 11))
		self.assertEqual(StockMovement.objects.get(product_id=5576, movement_type='stocktake').quantity, 11)

		# Applied with the live balance: nothing was added back, so there is nothing to correct.
		self.assertEqual(self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/corrections/').json()['products'], [])
		self.assertEqual(self.client.post(
			f'/api/stock/branch/stocktake-batches/{batch_id}/repair/',
			data=json.dumps({'pin': 'TransferPass4182!'}),
			content_type='application/json',
		).status_code, 400)

	def test_corrections_are_worked_out_on_the_website_then_applied(self):
		ProductCatalog.objects.create(branch='Mini Market', product_id=5237, product_name='BAKERS INN BREAD 700G #B', available_quantity=42)
		batch_id = self.client.post(
			'/api/stock/branch/stocktake-all/',
			data=json.dumps({'branch': 'Mini Market', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}),
			content_type='application/json',
		).json()['batch_id']
		# 1 sold while the adjustment waited; an older POSViewer then set the saved 42 anyway.
		StockMovement.objects.create(branch='Mini Market', product_id=5237, product_name='BAKERS INN BREAD 700G #B', movement_type='sold', quantity=1, source='POS sales')
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': f'STOCKTAKE_BULK_{batch_id}_5237', 'branch': 'Mini Market', 'success': True,
		}), content_type='application/json')

		preview = self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/corrections/').json()
		self.assertEqual(preview['units'], '1')
		row = preview['products'][0]
		self.assertEqual((row['before'], row['set_to'], row['added_back'], row['already_corrected'], row['to_apply']), ('41', '42', '1', '0', '1'))

		self.assertEqual(self.client.post(
			f'/api/stock/branch/stocktake-batches/{batch_id}/repair/', data=json.dumps({'pin': 'wrong'}), content_type='application/json',
		).status_code, 403)
		applied = self.client.post(
			f'/api/stock/branch/stocktake-batches/{batch_id}/repair/', data=json.dumps({'pin': 'TransferPass4182!'}), content_type='application/json',
		)
		self.assertEqual(applied.json()['queued'], 1)
		# Only POSViewer versions that understand corrections receive it.
		self.assertEqual(self.client.get('/api/branch-sync/?branch=Mini Market').json()['pending_transfers'], [])
		command = self.client.get('/api/stock/transfers/pending/?branch=Mini Market&limit=25&live=1').json()['pending_transfers'][0]
		self.assertEqual((command['repair_of'], command['repair_amount'], command['live_balance']), (f'STOCKTAKE_BULK_{batch_id}_5237', '1', True))
		# Nothing is corrected twice.
		self.assertEqual(self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/corrections/').json()['products'], [])

	def test_corrections_count_what_an_earlier_fix_already_took_off(self):
		ProductCatalog.objects.create(branch='The Place', product_id=4899, product_name='WILLARDS THINGZ 75G', available_quantity=44)
		batch_id = self.client.post(
			'/api/stock/branch/stocktake-all/', data=json.dumps({'branch': 'The Place', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}), content_type='application/json',
		).json()['batch_id']
		StockMovement.objects.create(branch='The Place', product_id=4899, product_name='WILLARDS THINGZ 75G', movement_type='sold', quantity=2, source='POS sales')
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': f'STOCKTAKE_BULK_{batch_id}_4899', 'branch': 'The Place', 'success': True,
		}), content_type='application/json')
		# An earlier fix (no recorded amount) already took the 2 off: 44 -> 42.
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_fix_4899', branch='The Place', product_id=4899, product_name='WILLARDS THINGZ 75G',
			quantity=44, target_quantity=44, repair_of=f'STOCKTAKE_BULK_{batch_id}_4899',
		)
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': 'STOCKTAKE_BULK_fix_4899', 'branch': 'The Place', 'success': True, 'branch_quantity': 42, 'movement_balance': 42,
		}), content_type='application/json')
		self.assertEqual(self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/corrections/').json()['products'], [])

	def test_adjustment_report_shows_why_a_product_failed(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=7001, product_name='Gone in Quantum', available_quantity=3)
		batch_id = self.client.post('/api/stock/branch/stocktake-all/', data=json.dumps({'branch': 'BranchA', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}), content_type='application/json').json()['batch_id']
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': f'STOCKTAKE_BULK_{batch_id}_7001', 'branch': 'BranchA', 'success': False,
			'error': 'Product 7001 was not found for company 412.',
		}), content_type='application/json')
		row = self.client.get(f'/api/stock/branch/stocktake-batches/{batch_id}/').json()['products'][0]
		self.assertEqual(row['error'], 'Product 7001 was not found for company 412.')
		self.assertIsNotNone(row['retry_after'])
		self.assertEqual(row['status'], 'pending')

	def test_set_stock_sets_one_product_to_the_counted_quantity(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=5576, product_name='WILLARDS CORNFLAKES 500G', available_quantity=12, pos_movement_balance=12)
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_old_5576', branch='BranchA', product_id=5576,
			product_name='WILLARDS CORNFLAKES 500G', quantity=12, target_quantity=12,
		)
		post = lambda **body: self.client.post('/api/stock/branch/stocktake-one/', data=json.dumps({
			'branch': 'BranchA', 'product_id': 5576, 'quantity': 11, 'pin': 'TransferPass4182!', 'reference': 'Monthly count', **body,
		}), content_type='application/json')
		self.assertEqual(post(pin='wrong').status_code, 403)
		self.assertEqual(post(quantity=-1).status_code, 400)
		response = post()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(StockTransfer.objects.get(transfer_id='STOCKTAKE_BULK_old_5576').status, 'cancelled')
		command = self.client.get('/api/stock/transfers/pending/?branch=BranchA&limit=25&live=1').json()['pending_transfers'][0]
		self.assertEqual((command['target_quantity'], command['live_balance']), ('11', False))
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': command['id'], 'branch': 'BranchA', 'success': True, 'branch_quantity': 11, 'movement_balance': 11,
		}), content_type='application/json')
		product = ProductCatalog.objects.get(branch='BranchA', product_id=5576)
		self.assertEqual((product.available_quantity, product.pos_movement_balance), (11, 11))

	def test_stock_take_needs_a_reference_that_shows_on_the_movement_history(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=5577, product_name='WILLARDS CORNFLAKES 1KG', available_quantity=12, pos_movement_balance=12)
		post = lambda **body: self.client.post('/api/stock/branch/stocktake-one/', data=json.dumps({
			'branch': 'BranchA', 'product_id': 5577, 'quantity': 9, 'pin': 'TransferPass4182!', **body,
		}), content_type='application/json')
		missing = post(reference='   ')
		self.assertEqual(missing.status_code, 400)
		self.assertIn('reference', missing.json()['message'].lower())
		self.assertFalse(StockTransfer.objects.exists())

		self.assertEqual(post(reference='Damaged boxes written off').status_code, 200)
		command = self.client.get('/api/stock/transfers/pending/?branch=BranchA&limit=25&live=1').json()['pending_transfers'][0]
		self.client.post('/api/stock/transfers/complete/', data=json.dumps({
			'transfer_id': command['id'], 'branch': 'BranchA', 'success': True, 'branch_quantity': 9, 'movement_balance': 9,
		}), content_type='application/json')
		movement = StockMovement.objects.get(product_id=5577, movement_type='stocktake')
		self.assertEqual(movement.reference, 'Damaged boxes written off')
		rows = self.client.get('/api/stock/movements/history/?branch=BranchA&product_id=5577').json()['movements']
		self.assertEqual(rows[0]['reference'], 'Damaged boxes written off')
		history = self.client.get('/api/stock/movement-adjustments/history/?q=damaged').json()['adjustments']
		self.assertEqual([row['reference'] for row in history], ['Damaged boxes written off'])

	def test_fix_command_carries_what_the_adjustment_set_and_earlier_fixes(self):
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_aaa_5237', branch='Mini Market', product_id=5237, product_name='BAKERS INN BREAD 700G #B',
			quantity=42, target_quantity=42, status='completed', before_branch_quantity=42, before_movement_balance=40,
		)
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_bbb_5237', branch='Mini Market', product_id=5237, product_name='BAKERS INN BREAD 700G #B',
			quantity=32, target_quantity=32, status='completed', repair_of='STOCKTAKE_BULK_aaa_5237',
		)
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_ccc_5237', branch='Mini Market', product_id=5237, product_name='BAKERS INN BREAD 700G #B',
			quantity=32, target_quantity=32, repair_of='STOCKTAKE_BULK_aaa_5237',
		)
		command = self.client.get('/api/stock/transfers/pending/?branch=Mini Market&limit=25&live=1').json()['pending_transfers'][0]
		self.assertEqual(command['id'], 'STOCKTAKE_BULK_ccc_5237')
		self.assertEqual((command['repair_target'], command['repair_drift'], command['repair_earlier']), ('42', '2', ['STOCKTAKE_BULK_bbb_5237']))

	def test_branch_stocktake_all_requires_a_branch(self):
		response = self.client.post(
			'/api/stock/branch/stocktake-all/',
			data=json.dumps({'pin': 'TransferPass4182!', 'reference': 'Monthly count'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['message'], 'Branch is required.')

	def test_branch_stocktake_all_requires_the_signed_in_users_pin(self):
		for pin in ('', 'incorrect-pin'):
			with self.subTest(pin='missing' if not pin else 'incorrect'):
				response = self.client.post(
					'/api/stock/branch/stocktake-all/',
					data=json.dumps({'branch': 'BranchA', 'pin': pin, 'reference': 'Monthly count'}),
					content_type='application/json',
				)
				self.assertEqual(response.status_code, 403)
		self.assertFalse(StockTransfer.objects.exists())

	def test_stocktake_batch_can_cancel_unclaimed_products_only(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=1101, product_name='First Product', available_quantity=2)
		ProductCatalog.objects.create(branch='BranchA', product_id=1102, product_name='Second Product', available_quantity=3)
		ProductCatalog.objects.create(branch='BranchA', product_id=1103, product_name='Claimed Product', available_quantity=4)
		queue_response = self.client.post(
			'/api/stock/branch/stocktake-all/',
			data=json.dumps({'branch': 'BranchA', 'pin': 'TransferPass4182!', 'reference': 'Monthly count'}),
			content_type='application/json',
		)
		batch_id = queue_response.json()['batch_id']
		batch_prefix = f'STOCKTAKE_BULK_{batch_id}_'
		transfers = list(StockTransfer.objects.filter(transfer_id__startswith=batch_prefix).order_by('product_id'))
		StockTransfer.objects.filter(pk=transfers[2].pk).update(claimed_at=timezone.now())
		cancel_one_response = self.client.post(
			f'/api/stock/branch/stocktake-batches/{batch_id}/',
			data=json.dumps({'transfer_id': transfers[0].transfer_id}),
			content_type='application/json',
		)
		self.assertEqual(cancel_one_response.status_code, 200)
		self.assertEqual(cancel_one_response.json()['cancelled_now'], 1)

		cancel_response = self.client.post(f'/api/stock/branch/stocktake-batches/{batch_id}/', data=json.dumps({}), content_type='application/json')

		self.assertEqual(cancel_response.status_code, 200)
		self.assertEqual(cancel_response.json()['cancelled_now'], 1)
		self.assertEqual(cancel_response.json()['counts']['in_progress'], 1)
		self.assertEqual(cancel_response.json()['counts']['cancelled'], 2)
		self.assertEqual(cancel_response.json()['counts']['pending'], 0)
		product_states = {product['product_id']: product for product in cancel_response.json()['products']}
		self.assertFalse(product_states[transfers[2].product_id]['can_cancel'])
		self.assertEqual(product_states[transfers[2].product_id]['status'], 'in_progress')

	def test_movement_adjustment_history_shows_actor_times_and_only_adjustments(self):
		completed_at = timezone.now()
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_AUDIT_COMPLETE', branch='BranchA', product_id=1201,
			product_name='Audit Product', quantity=0, target_quantity=0, created_by='transfer-admin',
			status='completed', completed_at=completed_at,
		)
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_AUDIT_PENDING', branch='BranchA', product_id=1202,
			product_name='Pending Audit Product', quantity=5, target_quantity=5, created_by='transfer-admin',
			status='pending', claimed_at=timezone.now(),
		)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_AUDIT_EXCLUDED', branch='BranchA', product_id=1203,
			product_name='Regular Transfer', quantity=5, created_by='transfer-admin',
		)

		page = self.client.get('/stock/movement-adjustments/')
		response = self.client.get('/api/stock/movement-adjustments/history/?branch=BranchA&q=transfer-admin')

		self.assertEqual(page.status_code, 200)
		self.assertContains(page, 'Movement adjustment history')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['total'], 2)
		adjustments = {row['product_id']: row for row in response.json()['adjustments']}
		self.assertEqual(adjustments[1201]['created_by'], 'transfer-admin')
		self.assertEqual(adjustments[1201]['quantity'], '0')
		self.assertTrue(adjustments[1201]['created_at'])
		self.assertEqual(adjustments[1201]['completed_at'], completed_at.isoformat())
		self.assertEqual(adjustments[1201]['status'], 'completed')
		self.assertEqual(adjustments[1202]['status'], 'in_progress')

	def test_stock_take_completion_does_not_duplicate_legacy_movement(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=7,
		)
		self.client.post(
			'/api/stock/main/adjust/',
			data=json.dumps({'product_id': 999, 'product_name': 'Test Product', 'quantity': 20, 'branch': 'BranchA', 'reference': 'Monthly count'}),
			content_type='application/json',
		)
		transfer = StockTransfer.objects.get()
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='stocktake', quantity=20, source=f'{transfer.created_by} (stock take)',
		)

		response = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(StockMovement.objects.filter(product_id=999, branch='BranchA').count(), 1)

	def test_stock_receipt_adds_new_stock_but_stock_take_overrides_branch_quantity(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=1000, product_name='Batch Product', available_quantity=7)
		normal_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_ADD_1000', branch='BranchA', product_id=1000,
			product_name='Batch Product', quantity=5,
		)

		response = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': normal_transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=1000).available_quantity, 12)

		stock_take_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_TAKE_1000', branch='BranchA', product_id=1000,
			product_name='Batch Product', quantity=20, target_quantity=20,
		)
		response = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': stock_take_transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=1000).available_quantity, 20)

	def test_main_stock_update_rejects_negative_stock_take(self):
		response = self.client.post(
			'/api/stock/main/adjust/',
			data=json.dumps({'product_id': 999, 'product_name': 'Test Product', 'quantity': -1}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 400)
		self.assertEqual(MainStockBalance.objects.get(product_id=999).quantity, 10)

	def test_transfer_is_only_claimed_by_its_branch(self):
		response = self.client.post(
			'/api/stock/transfers/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'product_name': 'Test Product', 'quantity': 5}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 202)

		wrong_branch = self.client.get('/api/branch-sync/?branch=TASHINGA')
		self.assertEqual(wrong_branch.json()['pending_transfers'], [])
		self.assertEqual(StockTransfer.objects.get().status, 'pending')

		branch_response = self.client.get('/api/branch-sync/?branch=BranchA')
		self.assertEqual(branch_response.json()['pending_transfers'][0]['branch'], 'BranchA')
		self.assertEqual(StockTransfer.objects.get().status, 'pending')
		self.assertIsNotNone(StockTransfer.objects.get().claimed_at)
		second_poll = self.client.get('/api/branch-sync/?branch=BranchA')
		self.assertEqual(second_poll.json()['pending_transfers'], [])

	def test_pending_transfers_can_be_claimed_several_at_a_time_in_order(self):
		for index in range(5):
			StockTransfer.objects.create(
				transfer_id=f'STOCKTAKE_BULK_{index}', branch='BranchA', product_id=2000 + index,
				product_name=f'P{index}', quantity=1, target_quantity=1,
			)
		first = self.client.get('/api/stock/transfers/pending/?branch=BranchA&limit=3').json()['pending_transfers']
		self.assertEqual([item['product_id'] for item in first], [2000, 2001, 2002])
		# Claimed ones are not handed out again; the next poll waits for them to finish.
		self.assertEqual(self.client.get('/api/stock/transfers/pending/?branch=BranchA&limit=3').json()['pending_transfers'], [])
		StockTransfer.objects.filter(product_id__in=[2000, 2001, 2002]).update(status='completed')
		next_batch = self.client.get('/api/stock/transfers/pending/?branch=BranchA&limit=50').json()['pending_transfers']
		self.assertEqual([item['product_id'] for item in next_batch], [2003, 2004])
		# Older POSViewer versions do not send a limit and still get one.
		StockTransfer.objects.filter(product_id__in=[2003, 2004]).update(claimed_at=None)
		self.assertEqual(len(self.client.get('/api/stock/transfers/pending/?branch=BranchA').json()['pending_transfers']), 1)

	def test_pending_transfer_queue_skips_failed_item_during_retry_backoff(self):
		first = StockTransfer.objects.create(
			transfer_id='TRANSFER_FIRST', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
		)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_SECOND', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=3,
		)

		first_poll = self.client.get('/api/stock/transfers/pending/?branch=BranchA')
		self.assertEqual(first_poll.json()['pending_transfers'][0]['id'], first.transfer_id)
		self.assertEqual(
			self.client.get('/api/stock/transfers/pending/?branch=BranchA').json()['pending_transfers'],
			[],
		)

		failed_response = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': first.transfer_id, 'branch': 'BranchA', 'success': False}),
			content_type='application/json',
		)
		self.assertEqual(failed_response.status_code, 200)
		first.refresh_from_db()
		self.assertEqual(first.retry_count, 1)
		self.assertGreater(first.retry_after, timezone.now() + timedelta(minutes=4))
		self.assertLess(first.retry_after, timezone.now() + timedelta(minutes=6))
		next_poll = self.client.get('/api/stock/transfers/pending/?branch=BranchA')
		self.assertEqual(next_poll.json()['pending_transfers'][0]['id'], 'TRANSFER_SECOND')
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': 'TRANSFER_SECOND', 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		StockTransfer.objects.filter(pk=first.pk).update(retry_after=timezone.now() - timedelta(seconds=1))
		retry_poll = self.client.get('/api/stock/transfers/pending/?branch=BranchA')
		self.assertEqual(retry_poll.json()['pending_transfers'][0]['id'], first.transfer_id)
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': first.transfer_id, 'branch': 'BranchA', 'success': False}),
			content_type='application/json',
		)
		first.refresh_from_db()
		self.assertEqual(first.retry_count, 2)
		self.assertGreater(first.retry_after, timezone.now() + timedelta(minutes=9))
		self.assertLess(first.retry_after, timezone.now() + timedelta(minutes=11))
		StockTransfer.objects.filter(pk=first.pk).update(retry_after=timezone.now() - timedelta(seconds=1))
		retry_poll = self.client.get('/api/stock/transfers/pending/?branch=BranchA')
		self.assertEqual(retry_poll.json()['pending_transfers'][0]['id'], first.transfer_id)

		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': first.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		first.refresh_from_db()
		self.assertEqual(first.retry_count, 0)
		self.assertIsNone(first.retry_after)
		next_poll = self.client.get('/api/stock/transfers/pending/?branch=BranchA')
		self.assertEqual(next_poll.json()['pending_transfers'], [])

	def test_stale_pending_transfers_are_retired_after_retry_limit(self):
		stale = StockTransfer.objects.create(
			transfer_id='TRANSFER_STALE', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
			retry_count=6,
			retry_after=timezone.now() - timedelta(hours=2),
		)
		current = StockTransfer.objects.create(
			transfer_id='TRANSFER_CURRENT', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=3,
		)

		response = self.client.get('/api/stock/transfers/pending/?branch=BranchA')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['pending_transfers'][0]['id'], current.transfer_id)
		stale.refresh_from_db()
		self.assertEqual(stale.status, 'failed')
		self.assertIsNone(stale.retry_after)

	def test_admin_can_only_delete_selected_pending_mini_market_transfers(self):
		pending = StockTransfer.objects.create(
			transfer_id='TRANSFER_MINI_PENDING', branch='Mini Market', product_id=999,
			product_name='Test Product', quantity=5,
		)
		other_branch = StockTransfer.objects.create(
			transfer_id='TRANSFER_OTHER_BRANCH', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=3,
		)
		completed = StockTransfer.objects.create(
			transfer_id='TRANSFER_MINI_COMPLETED', branch='Mini Market', product_id=999,
			product_name='Test Product', quantity=2, status='completed',
		)
		admin_url = '/admin/loraApi/stocktransfer/'
		selected_ids = [pending.pk, other_branch.pk, completed.pk]
		post_data = {
			'action': 'delete_pending_mini_market_transfers',
			'index': '0',
			'_selected_action': selected_ids,
		}

		confirmation = self.client.post(admin_url, post_data)
		self.assertEqual(confirmation.status_code, 200)
		self.assertContains(confirmation, 'Are you sure')

		post_data['post'] = 'yes'
		response = self.client.post(admin_url, post_data)
		self.assertEqual(response.status_code, 302)
		self.assertFalse(StockTransfer.objects.filter(pk=pending.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=other_branch.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=completed.pk).exists())

	def test_admin_can_delete_selected_pending_yeukai_transfers_but_not_stocktakes(self):
		pending_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_YEUKAI_4075_TEST', branch='YEUKAI', product_id=4075,
			product_name='HONEYPOT MAHEU', quantity=100,
		)
		stocktake = StockTransfer.objects.create(
			transfer_id='STOCKTAKE_YEUKAI_4367_TEST', branch='YEUKAI', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, target_quantity=240,
		)
		other_branch = StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCH_4075_TEST', branch='BranchA', product_id=4075,
			product_name='HONEYPOT MAHEU', quantity=100,
		)
		completed = StockTransfer.objects.create(
			transfer_id='TRANSFER_YEUKAI_4588_DONE', branch='YEUKAI', product_id=4588,
			product_name='GAMBUKAMBU', quantity=60, status='completed',
		)
		admin_url = '/admin/loraApi/stocktransfer/'
		post_data = {
			'action': 'delete_pending_yeukai_transfers',
			'index': '0',
			'_selected_action': [pending_transfer.pk, stocktake.pk, other_branch.pk, completed.pk],
		}

		confirmation = self.client.post(admin_url, post_data)
		self.assertEqual(confirmation.status_code, 200)
		self.assertContains(confirmation, 'Are you sure')

		post_data['post'] = 'yes'
		response = self.client.post(admin_url, post_data)
		self.assertEqual(response.status_code, 302)
		self.assertFalse(StockTransfer.objects.filter(pk=pending_transfer.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=stocktake.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=other_branch.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=completed.pk).exists())

	def test_admin_can_delete_only_selected_pending_yeukai_stocktakes(self):
		stocktake = StockTransfer.objects.create(
			transfer_id='STOCKTAKE_YEUKAI_4367_DELETE', branch='YEUKAI', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, target_quantity=240,
		)
		pending_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_YEUKAI_4367_KEEP', branch='YEUKAI', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240,
		)
		other_branch = StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BRANCH_4367_KEEP', branch='BranchA', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, target_quantity=240,
		)
		completed = StockTransfer.objects.create(
			transfer_id='STOCKTAKE_YEUKAI_4367_DONE', branch='YEUKAI', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, target_quantity=240, status='completed',
		)
		admin_url = '/admin/loraApi/stocktransfer/'
		post_data = {
			'action': 'delete_pending_yeukai_stocktakes',
			'index': '0',
			'_selected_action': [stocktake.pk, pending_transfer.pk, other_branch.pk, completed.pk],
		}

		confirmation = self.client.post(admin_url, post_data)
		self.assertEqual(confirmation.status_code, 200)
		self.assertContains(confirmation, 'Are you sure')

		post_data['post'] = 'yes'
		response = self.client.post(admin_url, post_data)
		self.assertEqual(response.status_code, 302)
		self.assertFalse(StockTransfer.objects.filter(pk=stocktake.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=pending_transfer.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=other_branch.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=completed.pk).exists())

	def test_admin_can_delete_selected_failed_yeukai_commands_only(self):
		failed_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_YEUKAI_FAILED_TEST', branch='YEUKAI', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, status='failed',
		)
		failed_stocktake = StockTransfer.objects.create(
			transfer_id='STOCKTAKE_YEUKAI_FAILED_TEST', branch='YEUKAI', product_id=4075,
			product_name='HONEYPOT MAHEU', quantity=100, target_quantity=100, status='failed',
		)
		pending = StockTransfer.objects.create(
			transfer_id='TRANSFER_YEUKAI_PENDING_KEEP', branch='YEUKAI', product_id=4588,
			product_name='GAMBUKAMBU', quantity=60,
		)
		completed = StockTransfer.objects.create(
			transfer_id='TRANSFER_YEUKAI_COMPLETED_KEEP', branch='YEUKAI', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, status='completed',
		)
		other_branch = StockTransfer.objects.create(
			transfer_id='TRANSFER_OTHER_FAILED_KEEP', branch='BranchA', product_id=4367,
			product_name='CAPTAIN GINGER', quantity=240, status='failed',
		)
		admin_url = '/admin/loraApi/stocktransfer/'
		post_data = {
			'action': 'delete_failed_yeukai_commands',
			'index': '0',
			'_selected_action': [
				failed_transfer.pk, failed_stocktake.pk, pending.pk, completed.pk, other_branch.pk,
			],
		}

		confirmation = self.client.post(admin_url, post_data)
		self.assertEqual(confirmation.status_code, 200)
		self.assertContains(confirmation, 'Are you sure')

		post_data['post'] = 'yes'
		response = self.client.post(admin_url, post_data)
		self.assertEqual(response.status_code, 302)
		self.assertFalse(StockTransfer.objects.filter(pk=failed_transfer.pk).exists())
		self.assertFalse(StockTransfer.objects.filter(pk=failed_stocktake.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=pending.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=completed.pk).exists())
		self.assertTrue(StockTransfer.objects.filter(pk=other_branch.pk).exists())

	def test_direct_send_adds_quantity_to_main_and_branch(self):
		MainStockBalance.objects.filter(product_id=999).update(quantity=150)
		response = self.client.post(
			'/api/stock/transfers/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'product_name': 'Test Product', 'quantity': 100}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(MainStockBalance.objects.get(product_id=999).quantity, 250)
		self.assertFalse(ProductCatalog.objects.filter(branch='BranchA', product_id=999).exists())
		self.assertEqual(StockTransfer.objects.get().quantity, 100)

	def test_transfer_adds_to_main_and_branch_and_marks_branch_target_pending(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10,
		)
		response = self.client.post(
			'/api/stock/transfers/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'product_name': 'Test Product', 'quantity': 5}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 202)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 10)
		transfer = StockTransfer.objects.get()
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		catalog = ProductCatalog.objects.get(branch='BranchA', product_id=999)
		self.assertEqual(MainStockBalance.objects.get(product_id=999).quantity, 15)
		self.assertEqual(catalog.available_quantity, 15)
		self.assertTrue(catalog.pending_stock_adjustment)
		self.assertEqual(catalog.pending_stock_quantity, 15)

	def test_transfer_is_counted_once_in_web_movement_balance(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10,
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='received', quantity=10, source='opening stock',
		)
		response = self.client.post(
			'/api/stock/transfers/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'product_name': 'Test Product', 'quantity': 10}),
			content_type='application/json',
		)
		transfer = StockTransfer.objects.get()

		self.assertEqual(response.status_code, 202)
		self.assertEqual(StockMovement.objects.filter(product_id=999, branch='BranchA').count(), 1)
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)

		product = self.client.get('/api/stock/summary/?branch=BranchA').json()['products'][0]
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 20)
		self.assertEqual(StockMovement.objects.filter(product_id=999, branch='BranchA').count(), 2)
		self.assertEqual(product['movement_balance'], '20')

	def test_movement_page_shows_who_sent_the_transfer(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=999, product_name='Test Product', available_quantity=0)
		self.client.post(
			'/api/stock/transfers/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'product_name': 'Test Product', 'quantity': 5}),
			content_type='application/json',
		)
		transfer = StockTransfer.objects.get()
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		movements = self.client.get('/api/stock/movements/history/?branch=BranchA&product_id=999').json()['movements']
		self.assertEqual([(item['movement_type'], item['source']) for item in movements], [
			('received', 'transfer-admin (transfer to BranchA)'),
		])

	def test_old_transfer_movements_get_the_user_who_sent_them(self):
		from django.apps import apps
		migration = importlib.import_module('loraApi.migrations.0044_transfer_movement_done_by')
		now = timezone.now()
		StockTransfer.objects.create(
			transfer_id='t-old', branch='BranchA', product_id=999, product_name='Test Product', quantity=5,
			status='completed', created_by='Anesu', completed_at=now,
		)
		old = StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', movement_type='received', quantity=5,
			source='Web stock transfer',
		)
		unmatched = StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', movement_type='received', quantity=7,
			source='Web stock transfer',
		)
		migration.name_transfer_movements(apps, None)
		old.refresh_from_db()
		unmatched.refresh_from_db()
		self.assertEqual(old.source, 'Anesu (transfer to BranchA)')
		self.assertEqual(unmatched.source, 'Web stock transfer')

	def test_stock_take_updates_main_and_branch_together(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=4,
		)
		response = self.client.post(
			'/api/stock/main/adjust/',
			data=json.dumps({'product_id': 999, 'product_name': 'Test Product', 'quantity': 12, 'branch': 'BranchA', 'reference': 'Monthly count'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(MainStockBalance.objects.get(product_id=999).quantity, 12)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 4)
		stock_take = StockTransfer.objects.get()
		self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': stock_take.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 12)
		self.assertFalse(StockMovement.objects.filter(product_id=999, movement_type='sold').exists())

	def test_repeated_success_acknowledgment_is_idempotent(self):
		transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCHA_999_TEST', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
		)
		payload = json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True})

		first = self.client.post('/api/stock/transfers/complete/', data=payload, content_type='application/json')
		completed_at = StockTransfer.objects.get().completed_at
		second = self.client.post('/api/stock/transfers/complete/', data=payload, content_type='application/json')

		self.assertEqual(first.status_code, 200)
		self.assertEqual(second.status_code, 200)
		self.assertEqual(StockTransfer.objects.get().status, 'completed')
		self.assertEqual(StockTransfer.objects.get().completed_at, completed_at)

	def test_successful_transfer_updates_branch_available_stock_once(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10,
		)
		transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCHA_999_AVAILABLE', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
		)
		payload = json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True})

		first = self.client.post('/api/stock/transfers/complete/', data=payload, content_type='application/json')
		second = self.client.post('/api/stock/transfers/complete/', data=payload, content_type='application/json')

		self.assertEqual(first.status_code, 200)
		self.assertEqual(second.status_code, 200)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=999).available_quantity, 15)

	def test_stock_summary_server_cursor_includes_completed_transfer_quantity(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10,
		)
		initial_summary = self.client.get('/api/stock/summary/?branch=BranchA').json()
		self.assertIn('as_of', initial_summary)
		transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCHA_999_CURSOR', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
		)

		completion = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		updated_summary = self.client.get(
			f"/api/stock/summary/?branch=BranchA&since={initial_summary['as_of']}"
		).json()

		self.assertEqual(completion.status_code, 200)
		self.assertTrue(updated_summary['changed'])
		self.assertEqual(updated_summary['products'][0]['available_quantity'], '15')

	def test_transfer_completion_merges_case_variant_catalog_rows(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1001, product_name='Test Product', available_quantity=10,
		)
		ProductCatalog.objects.create(
			branch='brancha', product_id=1001, product_name='Test Product', available_quantity=20,
		)
		transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCHA_1001_DUPLICATE', branch='BranchA', product_id=1001,
			product_name='Test Product', quantity=5,
		)

		response = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(ProductCatalog.objects.filter(branch__iexact='BranchA', product_id=1001).count(), 1)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=1001).available_quantity, 15)

	def test_transfer_completion_updates_movement_balance_without_snapshot_double_count(self):
		movement_date = timezone.localdate()
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10,
			pos_movement_date=movement_date, pos_sold_quantity=0, pos_received_quantity=2,
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='received', quantity=2, source='POS receiving',
		)
		transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCHA_999_MOVEMENT', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
		)

		completion = self.client.post(
			'/api/stock/transfers/complete/',
			data=json.dumps({'transfer_id': transfer.transfer_id, 'branch': 'BranchA', 'success': True}),
			content_type='application/json',
		)
		catalog = ProductCatalog.objects.get(branch='BranchA', product_id=999)
		self.assertEqual(completion.status_code, 200)
		self.assertEqual(catalog.available_quantity, 15)
		self.assertEqual(catalog.pos_received_quantity, 7)
		self.assertEqual(
			StockMovement.objects.filter(branch='BranchA', product_id=999, movement_type='received').count(),
			2,
		)

		snapshot = self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({
				'branch': 'BranchA',
				'movement_date': movement_date.isoformat(),
				'products': [{
					'product_id': 999, 'product_name': 'Test Product', 'available_quantity': 15,
					'sold_quantity': 0, 'received_quantity': 7,
				}],
			}),
			content_type='application/json',
		)
		self.assertEqual(snapshot.status_code, 200)
		self.assertEqual(
			StockMovement.objects.filter(branch='BranchA', product_id=999, movement_type='received').count(),
			2,
		)
		stock_summary = self.client.get('/api/stock/summary/?branch=BranchA').json()
		self.assertEqual(stock_summary['products'][0]['movement_balance'], '7')

	def test_branch_price_is_queued_for_all_confirmed_branches(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', selling_price='10.00',
		)
		ProductCatalog.objects.create(
			branch='BranchB', product_id=999, product_name='Test Product', selling_price='10.00',
		)
		ProductCatalog.objects.create(
			branch='BranchPending', product_id=999, product_name='Test Product', selling_price='10.00',
			branch_confirmed=False,
		)
		ProductCatalog.objects.create(
			branch='MAIN', product_id=999, product_name='Test Product', selling_price='10.00',
		)
		queued = self.client.post(
			'/api/stock/prices/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'product_name': 'Test Product', 'selling_price': '12.50'}),
			content_type='application/json',
		)

		self.assertEqual(queued.status_code, 202)
		self.assertEqual(queued.json()['branch_count'], 2)
		self.assertCountEqual(queued.json()['branches'], ['BranchA', 'BranchB'])
		for branch in ['BranchA', 'BranchB']:
			catalog = ProductCatalog.objects.get(branch=branch, product_id=999)
			self.assertEqual(catalog.selling_price, 10)
			self.assertTrue(catalog.pending_price_update)
			self.assertEqual(catalog.pending_selling_price, 12.5)

		confirmed = self.client.post(
			'/api/stock/prices/complete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 999, 'success': True}),
			content_type='application/json',
		)

		self.assertEqual(confirmed.status_code, 200)
		branch_a = ProductCatalog.objects.get(branch='BranchA', product_id=999)
		branch_b = ProductCatalog.objects.get(branch='BranchB', product_id=999)
		self.assertEqual(branch_a.selling_price, 12.5)
		self.assertFalse(branch_a.pending_price_update)
		self.assertEqual(branch_b.selling_price, 10)
		self.assertTrue(branch_b.pending_price_update)
		self.assertFalse(ProductCatalog.objects.get(branch='BranchPending', product_id=999).pending_price_update)
		self.assertFalse(ProductCatalog.objects.get(branch='MAIN', product_id=999).pending_price_update)

	def test_stock_summary_counts_queued_transfer_as_sent(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=0,
		)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_BRANCHA_999_QUEUED', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=5,
		)

		response = self.client.get('/api/stock/summary/?branch=brancha')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['products'][0]['sent_quantity'], '5')

	def test_stock_transfer_log_filters_by_creation_date(self):
		transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_DATE_FILTER', branch='BranchA', product_id=1001,
			product_name='Date Filter Product', quantity=3,
		)
		selected_date = timezone.localdate() - timedelta(days=1)
		created_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time()))
		StockTransfer.objects.filter(pk=transfer.pk).update(created_at=created_at)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_DATE_OTHER', branch='BranchA', product_id=1002,
			product_name='Other Date Product', quantity=2,
		)

		response = self.client.get('/api/stock/transfers/log/', {'date': selected_date.isoformat()})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['date'], selected_date.isoformat())
		self.assertEqual([item['transfer_id'] for item in response.json()['transfers']], ['TRANSFER_DATE_FILTER'])

	def test_stock_transfer_log_filters_by_branch_and_datetime_range(self):
		start = timezone.now() - timedelta(days=1)
		end = start + timedelta(hours=2)
		in_range = StockTransfer.objects.create(
			transfer_id='TRANSFER_RANGE_MATCH', branch='BranchA', product_id=1001,
			product_name='Range Match Product', quantity=3,
		)
		wrong_branch = StockTransfer.objects.create(
			transfer_id='TRANSFER_RANGE_BRANCH', branch='BranchB', product_id=1002,
			product_name='Wrong Branch Product', quantity=2,
		)
		out_of_range = StockTransfer.objects.create(
			transfer_id='TRANSFER_RANGE_TIME', branch='BranchA', product_id=1003,
			product_name='Outside Range Product', quantity=1,
		)
		StockTransfer.objects.filter(pk=in_range.pk).update(created_at=start + timedelta(minutes=30))
		StockTransfer.objects.filter(pk=wrong_branch.pk).update(created_at=start + timedelta(minutes=45))
		StockTransfer.objects.filter(pk=out_of_range.pk).update(created_at=end + timedelta(minutes=1))

		response = self.client.get('/api/stock/transfers/log/', {
			'branch': 'brancha',
			'start_datetime': start.isoformat(),
			'end_datetime': end.isoformat(),
		})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			[item['transfer_id'] for item in response.json()['transfers']],
			['TRANSFER_RANGE_MATCH'],
		)

	def test_stock_transfer_log_searches_by_product_name_or_id(self):
		StockTransfer.objects.create(
			transfer_id='TRANSFER_SEARCH_NAME', branch='BranchA', product_id=2001,
			product_name='Green Tea', quantity=3,
		)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_SEARCH_ID', branch='BranchB', product_id=2002,
			product_name='Coffee Beans', quantity=2,
		)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_SEARCH_OTHER', branch='BranchA', product_id=3001,
			product_name='Rice', quantity=1,
		)

		by_name = self.client.get('/api/stock/transfers/log/', {'product': 'tea'})
		by_id = self.client.get('/api/stock/transfers/log/', {'product': '2002'})
		selected_product = self.client.get('/api/stock/transfers/log/', {'product_id': '2002'})

		self.assertEqual(
			[item['transfer_id'] for item in by_name.json()['transfers']],
			['TRANSFER_SEARCH_NAME'],
		)
		self.assertEqual(
			[item['transfer_id'] for item in by_id.json()['transfers']],
			['TRANSFER_SEARCH_ID'],
		)
		self.assertEqual(selected_product.status_code, 200)
		self.assertEqual(
			[item['transfer_id'] for item in selected_product.json()['transfers']],
			['TRANSFER_SEARCH_ID'],
		)

	def test_stock_transfer_log_rejects_incomplete_or_reversed_datetime_range(self):
		incomplete = self.client.get('/api/stock/transfers/log/', {'start_datetime': timezone.now().isoformat()})
		reversed_range = self.client.get('/api/stock/transfers/log/', {
			'start_datetime': (timezone.now() + timedelta(hours=1)).isoformat(),
			'end_datetime': timezone.now().isoformat(),
		})

		self.assertEqual(incomplete.status_code, 400)
		self.assertEqual(reversed_range.status_code, 400)

	def test_stock_transfer_history_page_shows_branch_and_time_filters(self):
		StockTransfer.objects.create(
			transfer_id='TRANSFER_HISTORY_PAGE', branch='Offline Branch', product_id=1001,
			product_name='History Page Product', quantity=1,
		)

		response = self.client.get('/stock/transfers/history/')

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'Stock transfer history')
		self.assertContains(response, 'Offline Branch')
		self.assertContains(response, 'From date &amp; time')
		self.assertContains(response, 'To date &amp; time')
		self.assertContains(response, 'Product search')
		self.assertContains(response, 'Type to find and select a product')
		self.assertContains(response, 'product-options')

	def test_stock_summary_returns_only_changed_products(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=1001, product_name='Test Product')
		ProductCatalog.objects.filter(product_id=1001).update(updated_at=timezone.now() - timedelta(minutes=10))
		no_changes = self.client.get('/api/stock/summary/', {
			'branch': 'BranchA',
			'since': (timezone.now() - timedelta(minutes=1)).isoformat(),
		})
		self.assertFalse(no_changes.json()['changed'])
		self.assertEqual(no_changes.json()['products'], [])

		change_start = timezone.now()
		product = ProductCatalog.objects.get(product_id=1001)
		product.available_quantity = 7
		product.save()
		changed = self.client.get('/api/stock/summary/', {
			'branch': 'BranchA',
			'since': change_start.isoformat(),
		})
		self.assertFalse(changed.json()['full'])
		self.assertEqual([item['product_id'] for item in changed.json()['products']], [1001])

	def test_product_sync_inbox_returns_only_changed_products(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=1101, product_name='Test Product')
		ProductCatalog.objects.filter(product_id=1101).update(updated_at=timezone.now() - timedelta(minutes=10))
		no_changes = self.client.get('/api/products/inbox/', {
			'since': (timezone.now() - timedelta(minutes=1)).isoformat(),
		})
		self.assertFalse(no_changes.json()['changed'])
		self.assertEqual(no_changes.json()['products'], [])

		change_start = timezone.now()
		product = ProductCatalog.objects.get(product_id=1101)
		product.available_quantity = 8
		product.save()
		changed = self.client.get('/api/products/inbox/', {'since': change_start.isoformat()})
		self.assertFalse(changed.json()['full'])
		self.assertEqual([item['product_id'] for item in changed.json()['products']], [1101])

	def test_shared_product_catalog_exposes_products_for_branch_sync(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1101, product_name='Branch Product',
			product_code='B-1101', barcode='111', selling_price='8.00', tax_rate='5.00',
		)
		ProductCatalog.objects.create(
			branch='MAIN', product_id=1101, product_name='Canonical Product',
			product_code='M-1101', barcode='222', selling_price='10.00', tax_rate='7.50',
		)

		response = self.client.get('/api/products/shared/')

		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.json()['full'])
		self.assertEqual(response.json()['products'], [{
			'product_id': 1101,
			'product_name': 'Canonical Product',
			'product_code': 'M-1101',
			'barcode': '222',
			'selling_price': '10.00',
			'tax_rate': '7.50',
		}])

	def test_branch_price_update_refreshes_shared_catalog_price(self):
		for branch in ('BranchA', 'BranchB', 'MAIN'):
			ProductCatalog.objects.create(
				branch=branch, product_id=1201, product_name='Priced Product', selling_price='10.00',
			)

		queued = self.client.post(
			'/api/stock/prices/',
			data=json.dumps({
				'branch': 'BranchA', 'product_id': 1201,
				'product_name': 'Priced Product', 'selling_price': '12.50',
			}),
			content_type='application/json',
		)

		self.assertEqual(queued.status_code, 202)
		self.assertEqual(str(ProductCatalog.objects.get(branch='MAIN', product_id=1201).selling_price), '12.50')
		shared = self.client.get('/api/products/shared/')
		self.assertEqual(shared.status_code, 200)
		product = next(item for item in shared.json()['products'] if item['product_id'] == 1201)
		self.assertEqual(product['selling_price'], '12.50')

	def test_branch_list_excludes_catalog_branch_without_heartbeat(self):
		ProductCatalog.objects.create(
			branch='Offline Branch', product_id=1000, product_name='Offline Product',
		)

		response = self.client.get('/api/branches/')

		self.assertEqual(response.status_code, 200)
		self.assertNotIn('Offline Branch', [item['name'] for item in response.json()['branches']])

	def test_branch_list_accepts_only_online_branch_pc_heartbeats(self):
		main_response = self.client.post(
			'/api/branches/',
			data=json.dumps({'branch': 'CloudPOS', 'device_role': 'Main PC'}),
			content_type='application/json',
		)
		branch_response = self.client.post(
			'/api/branches/',
			data=json.dumps({'branch': 'Online Branch', 'device_role': 'Branch PC'}),
			content_type='application/json',
		)

		self.assertEqual(main_response.status_code, 400)
		self.assertEqual(branch_response.status_code, 200)
		branches = self.client.get('/api/branches/').json()['branches']
		self.assertEqual([item['name'] for item in branches], ['Online Branch'])

	def test_branch_list_supports_twelve_online_branch_pc_heartbeats(self):
		for index in range(1, 13):
			response = self.client.post(
				'/api/branches/',
				data=json.dumps({'branch': f'Branch {index}', 'device_role': 'Branch PC'}),
				content_type='application/json',
			)
			self.assertEqual(response.status_code, 200)

		branches = self.client.get('/api/branches/').json()['branches']
		self.assertEqual(len(branches), 12)

	def test_publish_product_catalog_upserts_products(self):
		response = self.client.post(
			'/api/products/publish/',
			data=json.dumps({'products': [{
				'branch': 'BranchA', 'product_id': 1002, 'product_name': 'Published Product',
				'available_quantity': 8, 'selling_price': '12.50', 'tax_rate': '5',
			}]}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['updated'], 1)
		product = ProductCatalog.objects.get(branch='BranchA', product_id=1002)
		self.assertEqual(product.product_name, 'Published Product')
		self.assertEqual(product.available_quantity, 8)
		self.assertEqual(str(product.tax_rate), '5.00')

	def test_publish_product_catalog_keeps_existing_tax_rate_when_payload_omits_it(self):
		ProductCatalog.objects.create(
			branch='MAIN', product_id=1003, product_name='Published Product Existing Tax',
			selling_price='12.50', tax_rate='12.50', branch_confirmed=True,
		)
		response = self.client.post(
			'/api/products/publish/',
			data=json.dumps({'products': [{
				'branch': 'BranchA', 'product_id': 1003, 'product_name': 'Published Product Existing Tax',
				'available_quantity': 8, 'selling_price': '12.50',
			}]}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=1003).tax_rate), '12.50')

	def test_web_can_queue_branch_product_and_branch_can_acknowledge_it(self):
		BranchHeartbeat.objects.create(branch='BranchB', last_seen=timezone.now())
		BranchHeartbeat.objects.create(branch='Offline Branch', last_seen=timezone.now() - timedelta(days=1))
		response = self.client.post(
			'/api/products/create/',
			data=json.dumps({
				'branch': 'BranchA', 'product_name': 'New Branch Product',
				'product_id': '12100001', 'product_code': 'NEW-001', 'barcode': '990001', 'initial_quantity': '8', 'selling_price': '4.25', 'tax_rate': '7.50',
				'cost_price': '3.10',
			}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['cost_price'], '3.10')
		self.assertEqual(set(response.json()['branches']), {'BranchA', 'BranchB', 'Offline Branch'})
		product_id = response.json()['product_id']
		self.assertEqual(product_id, 12_100_001)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=product_id).product_code, '12100002')
		self.assertTrue(ProductCatalog.objects.get(branch='BranchB', product_id=product_id).pending_product_creation)
		self.assertTrue(ProductCatalog.objects.get(branch='Offline Branch', product_id=product_id).pending_product_creation)
		self.assertFalse(ProductCatalog.objects.get(branch='BranchA', product_id=product_id).branch_confirmed)
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=product_id).pending_stock_quantity, 0)
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=product_id).tax_rate), '7.50')
		not_visible = self.client.get('/api/products/?branch=BranchA&q=New%20Branch%20Product')
		self.assertEqual(not_visible.status_code, 200)
		self.assertEqual(not_visible.json()['products'], [])

		poll = self.client.get('/api/branch-sync/?branch=BranchA')
		self.assertEqual(poll.status_code, 200)
		self.assertEqual(poll.json()['pending_product_creations'][0]['product_name'], 'New Branch Product')
		self.assertEqual(poll.json()['pending_product_creations'][0]['initial_quantity'], '0')
		self.assertEqual(poll.json()['pending_product_creations'][0]['tax_rate'], '7.50')
		self.assertEqual(poll.json()['pending_product_creations'][0]['cost_price'], '3.10')

		complete = self.client.post(
			'/api/products/create/complete/',
			data=json.dumps({'branch': 'BranchA', 'product_id': product_id, 'actual_product_id': 2001, 'success': True}),
			content_type='application/json',
		)
		self.assertEqual(complete.status_code, 200)
		product = ProductCatalog.objects.get(branch='BranchA', product_id=2001)
		self.assertFalse(product.pending_product_creation)
		self.assertTrue(product.branch_confirmed)
		self.assertEqual(str(product.tax_rate), '7.50')
		self.assertEqual(str(ProductCatalog.objects.get(branch='MAIN', product_id=2001).tax_rate), '7.50')
		self.assertEqual(str(ProductCatalog.objects.get(branch='MAIN', product_id=2001).cost_price), '3.10')
		catalog_entry = next(item for item in self.client.get('/api/products/shared/').json()['products'] if item['product_id'] == 2001)
		self.assertEqual(catalog_entry['cost_price'], '3.10')
		visible = self.client.get('/api/products/?branch=BranchA&q=New%20Branch%20Product')
		self.assertEqual([item['product_id'] for item in visible.json()['products']], [2001])
		main_products = self.client.get('/api/products/?branch=MAIN&q=New%20Branch%20Product')
		self.assertEqual([item['product_id'] for item in main_products.json()['products']], [2001])
		transfer = self.client.post(
			'/api/stock/transfers/',
			data=json.dumps({'branch': 'BranchA', 'product_id': 2001, 'product_name': 'New Branch Product', 'quantity': 6}),
			content_type='application/json',
		)
		self.assertEqual(transfer.status_code, 202)
		self.assertEqual(MainStockBalance.objects.get(product_id=2001).quantity, 6)

	def test_new_product_needs_a_cost_price_above_zero(self):
		for cost in (None, '', '0', '0.00', '-1', 'abc'):
			with self.subTest(cost=cost):
				body = {'branch': 'BranchA', 'product_name': 'No Cost Product', 'selling_price': '2.00'}
				if cost is not None:
					body['cost_price'] = cost
				response = self.client.post('/api/products/create/', data=json.dumps(body), content_type='application/json')
				self.assertEqual(response.status_code, 400)
				if cost != 'abc':
					self.assertEqual(response.json()['message'], 'Enter a cost price greater than zero.')
		self.assertFalse(ProductCatalog.objects.filter(product_name='No Cost Product').exists())

	def test_web_rejects_main_as_branch_product_target(self):
		response = self.client.post(
			'/api/products/create/',
			data=json.dumps({'branch': 'MAIN', 'product_name': 'Invalid Product', 'selling_price': '1.00'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 400)

	def test_web_rejects_product_id_above_sql_integer_limit(self):
		response = self.client.post(
			'/api/products/create/',
			data=json.dumps({
				'branch': 'BranchA', 'product_id': '12100000324',
				'product_name': 'TEST FOR ALL BRANCHIES', 'product_code': '12100000325',
				'initial_quantity': '0', 'selling_price': '1',
			}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['message'], 'Product ID cannot exceed 2147483647.')
		self.assertFalse(ProductCatalog.objects.filter(product_id=12100000324).exists())

	def test_taken_product_id_moves_to_the_next_free_one(self):
		ProductCatalog.objects.create(branch='BranchA', product_id=12100002, product_name='Existing Product')
		ProductDeletionRequest.objects.create(branch='BranchA', product_id=12100003, product_name='Deleted Product')
		response = self.client.post(
			'/api/products/create/',
			data=json.dumps({'branch': 'BranchB', 'product_id': 12100002, 'product_name': 'Duplicate Product', 'selling_price': '1.00', 'cost_price': '0.80'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(response.json()['product_id'], 12100004)
		self.assertTrue(response.json()['skipped_taken_id'])
		self.assertEqual(ProductCatalog.objects.get(branch='BranchA', product_id=12100002).product_name, 'Existing Product')

	def test_next_product_id_starts_after_the_last_one_used(self):
		self.assertEqual(self.client.get('/api/products/next-id/').json(), {'status': 'ok', 'last_product_id': None, 'next_product_id': 12100000})
		created = self.client.post('/api/products/create/', data=json.dumps({
			'branch': 'BranchA', 'product_id': 12100050, 'product_name': 'Far Product', 'selling_price': '1.00', 'cost_price': '0.80',
		}), content_type='application/json').json()
		self.assertEqual(created['product_id'], 12100050)
		# Even after the branch moves the product to its own ID, the last one used is kept.
		ProductCatalog.objects.filter(product_id=12100050).update(product_id=2005)
		data = self.client.get('/api/products/next-id/').json()
		self.assertEqual((data['last_product_id'], data['next_product_id']), (12100050, 12100051))
		auto = self.client.post('/api/products/create/', data=json.dumps({
			'branch': 'BranchA', 'product_name': 'Auto Product', 'selling_price': '1.00', 'cost_price': '0.80',
		}), content_type='application/json').json()
		self.assertEqual(auto['product_id'], 12100051)
		self.assertFalse(auto['skipped_taken_id'])

	def test_branch_sync_clears_pending_flags_for_all_branches_when_no_branch_filter_is_used(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=6001, product_name='Pending BranchA Product',
			product_code='6001', pending_product_creation=True, pending_stock_quantity=5,
			branch_confirmed=False,
		)
		ProductCatalog.objects.create(
			branch='BranchB', product_id=6002, product_name='Pending BranchB Product',
			product_code='6002', selling_price='10.00', pending_price_update=True,
			pending_selling_price='12.50', branch_confirmed=True,
		)

		response = self.client.get('/api/branch-sync/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['pending_price_updates'], [])
		self.assertEqual(response.json()['pending_product_creations'], [])
		self.assertFalse(ProductCatalog.objects.filter(pending_product_creation=True).exists())
		self.assertFalse(ProductCatalog.objects.filter(pending_price_update=True).exists())

	def test_web_can_queue_and_branch_can_claim_invoice_reprint(self):
		response = self.client.post(
			'/api/invoice-reprint/',
			data=json.dumps({'branch': 'BranchA', 'invoice': 'INV-100'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		poll = self.client.get('/api/branch-sync/?branch=BranchA')
		self.assertEqual(poll.status_code, 200)
		self.assertEqual(poll.json()['pending_invoice_reprints'][0]['invoice'], 'INV-100')
		request_id = poll.json()['pending_invoice_reprints'][0]['request_id']
		complete = self.client.post(
			'/api/invoice-reprint/complete/',
			data=json.dumps({'request_id': request_id, 'success': True}),
			content_type='application/json',
		)
		self.assertEqual(complete.status_code, 200)
		self.assertEqual(InvoiceReprintRequest.objects.get(request_id=request_id).status, 'completed')

	def test_product_search_matches_code_barcode_and_id(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1001, product_name='Search Product',
			product_code='CODE-1001', barcode='BAR-1001',
		)

		for query in ('CODE-1001', 'BAR-1001', '1001'):
			response = self.client.get(f'/api/products/?branch=BranchA&q={query}')
			self.assertEqual(response.status_code, 200)
			self.assertEqual([item['product_id'] for item in response.json()['products']], [1001])

	def test_stock_summary_sold_and_received_are_daily_for_selected_branch(self):
		from django.utils import timezone
		from datetime import timedelta

		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10, sold_quantity=99,
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='received', quantity=5, source='today',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='sold', quantity=3, source='today',
		)
		old_movement = StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='sold', quantity=40, source='yesterday',
		)
		StockMovement.objects.filter(pk=old_movement.pk).update(
			created_at=timezone.now() - timedelta(days=1),
		)
		StockMovement.objects.create(
			branch='BranchB', product_id=999, product_name='Test Product',
			movement_type='received', quantity=70, source='other branch',
		)

		response = self.client.get('/api/stock/summary/?branch=BranchA')

		self.assertEqual(response.status_code, 200)
		product = response.json()['products'][0]
		self.assertEqual(product['received_quantity'], '5')
		self.assertEqual(product['sold_quantity'], '3')

	def test_stock_summary_filters_sent_and_sold_by_selected_date(self):
		selected_date = timezone.localdate() - timedelta(days=1)
		ProductCatalog.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product', available_quantity=10,
		)
		old_sale = StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='sold', quantity=4, source='historical sale',
		)
		selected_day_start = timezone.make_aware(datetime.combine(selected_date, datetime.min.time()))
		StockMovement.objects.filter(pk=old_sale.pk).update(created_at=selected_day_start)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='sold', quantity=2, source='today sale',
		)
		old_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_SELECTED_DAY', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=7,
		)
		StockTransfer.objects.filter(pk=old_transfer.pk).update(created_at=selected_day_start)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_TODAY', branch='BranchA', product_id=999,
			product_name='Test Product', quantity=11,
		)

		response = self.client.get('/api/stock/summary/', {
			'branch': 'BranchA',
			'date': selected_date.isoformat(),
		})

		self.assertEqual(response.status_code, 200)
		product = response.json()['products'][0]
		self.assertEqual(product['sold_quantity'], '4')
		self.assertEqual(product['sent_quantity'], '7')

	def test_stock_summary_sent_excludes_stock_takes(self):
		ProductCatalog.objects.create(
			branch='SentCheckBranch', product_id=1210000002, product_name='TEST PRODUCT', available_quantity=100,
		)
		StockTransfer.objects.create(
			transfer_id='TRANSFER_SENT', branch='SentCheckBranch', product_id=1210000002,
			product_name='TEST PRODUCT', quantity=100, status='completed',
		)
		StockTransfer.objects.create(
			transfer_id='STOCKTAKE_BULK_x_1210000002', branch='SentCheckBranch', product_id=1210000002,
			product_name='TEST PRODUCT', quantity=100, target_quantity=100, status='completed',
		)

		response = self.client.get('/api/stock/summary/', {'branch': 'SentCheckBranch'})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['products'][0]['sent_quantity'], '100')

	def test_stock_summary_lists_the_movement_types_of_the_selected_day(self):
		selected_date = timezone.localdate() - timedelta(days=1)
		day_start = timezone.make_aware(datetime.combine(selected_date, datetime.min.time()))
		for product_id in (1201, 1202):
			ProductCatalog.objects.create(branch='BranchA', product_id=product_id, product_name=f'P{product_id}', available_quantity=5)
		for movement_type in ('maintained', 'sold', 'sold'):
			movement = StockMovement.objects.create(
				branch='BranchA', product_id=1201, product_name='P1201', movement_type=movement_type, quantity=1, source='test',
			)
			StockMovement.objects.filter(pk=movement.pk).update(created_at=day_start)
		StockMovement.objects.create(
			branch='BranchA', product_id=1202, product_name='P1202', movement_type='received', quantity=3, source='today',
		)

		response = self.client.get('/api/stock/summary/', {'branch': 'BranchA', 'date': selected_date.isoformat()})

		products = {item['product_id']: item for item in response.json()['products']}
		self.assertEqual(products[1201]['day_movements'], ['maintained', 'sold'])
		self.assertEqual(products[1202]['day_movements'], [])

	def test_stock_summary_shows_the_quantum_movement_balance_beside_the_branch_balance(self):
		snapshot = lambda **extra: self.client.post('/api/stock/snapshot/', data=json.dumps({
			'branch': 'BranchA',
			'products': [{'product_id': 5576, 'product_name': 'WILLARDS CORNFLAKES 500G', 'available_quantity': '12', **extra}],
		}), content_type='application/json')
		self.assertEqual(snapshot().status_code, 200)
		product = self.client.get('/api/stock/summary/', {'branch': 'BranchA'}).json()['products'][0]
		self.assertEqual(product['available_quantity'], '12')

		self.assertEqual(snapshot(movement_balance='-6.00000').status_code, 200)
		cache.clear()
		product = next(
			item for item in self.client.get('/api/stock/summary/', {'branch': 'BranchA'}).json()['products']
			if item['product_id'] == 5576
		)
		self.assertEqual(product['available_quantity'], '12')
		self.assertEqual(product['movement_balance'], '-6')

	def test_stock_summary_rejects_invalid_selected_date(self):
		response = self.client.get('/api/stock/summary/?branch=BranchA&date=not-a-date')
		self.assertEqual(response.status_code, 400)

	def test_stock_summary_reports_negative_movement_balance_for_branch_products(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1001, product_name='Negative movement product', available_quantity=4,
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1001, product_name='Negative movement product',
			movement_type='received', quantity=5, source='opening stock',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1001, product_name='Negative movement product',
			movement_type='sold', quantity=8, source='sale',
		)

		response = self.client.get('/api/stock/summary/?branch=BranchA')

		self.assertEqual(response.status_code, 200)
		product = response.json()['products'][0]
		self.assertEqual(product['available_quantity'], '4')
		self.assertEqual(product['movement_balance'], '-3')

	def test_pos_stock_snapshot_updates_negative_balance_and_is_idempotent(self):
		from django.utils import timezone

		ProductCatalog.objects.create(
			branch='BranchA', product_id=1004, product_name='TEST PRODUCT',
			product_code='1005', available_quantity=300,
			pos_movement_date=timezone.localdate(), pos_sold_quantity=400, pos_received_quantity=500,
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1004, product_name='TEST PRODUCT',
			movement_type='adjusted', quantity=500, source='previous snapshot',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1004, product_name='TEST PRODUCT',
			movement_type='received', quantity=100, source='receipt',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1004, product_name='TEST PRODUCT',
			movement_type='sold', quantity=300, source='sale',
		)
		payload = {'branch': 'BranchA', 'products': [{
			'product_id': 1004, 'product_name': 'TEST PRODUCT', 'product_code': '1005',
			'available_quantity': -700, 'sold_quantity': 1011, 'received_quantity': 1200,
		}], 'movement_date': timezone.localdate().isoformat()}

		first_response = self.client.post(
			'/api/stock/snapshot/', data=json.dumps(payload), content_type='application/json',
		)
		second_response = self.client.post(
			'/api/stock/snapshot/', data=json.dumps(payload), content_type='application/json',
		)
		summary = self.client.get('/api/stock/summary/?branch=BranchA').json()

		self.assertEqual(first_response.status_code, 200)
		self.assertEqual(first_response.json()['movements_recorded'], 3)
		self.assertEqual(second_response.status_code, 200)
		self.assertEqual(second_response.json()['movements_recorded'], 0)
		self.assertEqual(StockMovement.objects.filter(
			branch='BranchA', product_id=1004, source='pos_stock_snapshot',
		).count(), 1)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1004, source='POS sales',
		).quantity, 611)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1004, source='POS receiving',
		).quantity, 700)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1004, source='pos_stock_snapshot',
		).movement_type, 'maintained')
		product = next(item for item in summary['products'] if item['product_id'] == 1004)
		self.assertEqual(product['available_quantity'], '-700')
		self.assertEqual(product['movement_balance'], '-700')
		self.assertEqual(product['sold_quantity'], '1011')
		self.assertEqual(product['received_quantity'], '1200')

	def test_pos_sales_delta_does_not_create_maintained_movement(self):
		from django.utils import timezone

		ProductCatalog.objects.create(
			branch='BranchA', product_id=1005, product_name='POS Sale Product',
			available_quantity=500, pos_movement_date=timezone.localdate(),
			pos_sold_quantity=300, pos_received_quantity=50,
		)
		payload = {'branch': 'BranchA', 'products': [{
			'product_id': 1005, 'product_name': 'POS Sale Product',
			'available_quantity': 400, 'sold_quantity': 400, 'received_quantity': 50,
		}], 'movement_date': timezone.localdate().isoformat()}

		response = self.client.post(
			'/api/stock/snapshot/', data=json.dumps(payload), content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['movements_recorded'], 1)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1005, source='POS sales',
		).quantity, 100)
		self.assertFalse(StockMovement.objects.filter(
			branch='BranchA', product_id=1005, movement_type='maintained',
		).exists())

	def test_first_pos_snapshot_handles_missing_movement_counters(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1010, product_name='First snapshot product',
			available_quantity=10,
		)
		response = self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchA', 'products': [{
				'product_id': 1010, 'product_name': 'First snapshot product',
				'available_quantity': 9, 'sold_quantity': 3, 'received_quantity': 2,
			}]}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1010, source='POS sales',
		).quantity, 3)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1010, source='POS receiving',
		).quantity, 2)

	def _post_snapshot_with_tax(self, product_id, tax_rate):
		return self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchA', 'products': [{
				'product_id': product_id, 'product_name': 'Taxed POS Product',
				'available_quantity': 5, 'tax_rate': tax_rate,
			}]}),
			content_type='application/json',
		)

	def test_pos_stock_snapshot_fills_missing_web_tax_rate(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1020, product_name='Taxed POS Product', available_quantity=5,
		)
		response = self._post_snapshot_with_tax(1020, '15')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=1020).tax_rate), '15.00')

	def test_pos_stock_snapshot_sets_tax_rate_on_new_product(self):
		response = self._post_snapshot_with_tax(1021, '15.5')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=1021).tax_rate), '15.50')

	def test_pos_stock_snapshot_never_overwrites_web_tax_rate(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1022, product_name='Taxed POS Product',
			available_quantity=5, tax_rate='7.50',
		)
		response = self._post_snapshot_with_tax(1022, '15')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(str(ProductCatalog.objects.get(branch='BranchA', product_id=1022).tax_rate), '7.50')

	def test_pos_stock_snapshot_ignores_invalid_tax_rate_without_rejecting_sync(self):
		ProductCatalog.objects.create(
			branch='BranchA', product_id=1023, product_name='Taxed POS Product', available_quantity=1,
		)
		response = self._post_snapshot_with_tax(1023, 'not-a-number')

		self.assertEqual(response.status_code, 200)
		product = ProductCatalog.objects.get(branch='BranchA', product_id=1023)
		self.assertEqual(product.available_quantity, 5)
		self.assertEqual(str(product.tax_rate), '0.00')

	def test_pos_stock_snapshot_normalizes_signed_sales_counters(self):
		from django.utils import timezone

		ProductCatalog.objects.create(
			branch='BranchA', product_id=1006, product_name='Signed POS Sale Product',
			available_quantity=200, pos_movement_date=timezone.localdate(),
			pos_sold_quantity=-300, pos_received_quantity=0,
		)
		response = self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'BranchA', 'products': [{
				'product_id': 1006, 'product_name': 'Signed POS Sale Product',
				'available_quantity': 100, 'sold_quantity': -400, 'received_quantity': 0,
			}], 'movement_date': timezone.localdate().isoformat()}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(StockMovement.objects.get(
			branch='BranchA', product_id=1006, source='POS sales',
		).quantity, 100)
		self.assertEqual(ProductCatalog.objects.get(product_id=1006).pos_sold_quantity, 400)

	def test_stock_activity_includes_completed_transfers_without_duplicate_movements(self):
		from django.utils import timezone

		legacy_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_ACTIVITY_LEGACY', branch='BranchA', product_id=1007,
			product_name='Legacy transfer product', quantity=4, status='completed',
			created_by='admin', completed_at=timezone.now(),
		)
		paired_transfer = StockTransfer.objects.create(
			transfer_id='TRANSFER_ACTIVITY_PAIRED', branch='BranchA', product_id=1008,
			product_name='Paired transfer product', quantity=6, status='completed',
			created_by='admin', completed_at=timezone.now(),
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1008, product_name='Paired transfer product',
			movement_type='received', quantity=6,
			source='admin (transfer to BranchA)',
		)

		response = self.client.get('/api/stock/movements/', {
			'branch': 'BranchA', 'date': timezone.localdate().isoformat(),
		})
		movements = response.json()['movements']

		self.assertEqual(response.status_code, 200)
		self.assertEqual(sum(item['product_id'] == legacy_transfer.product_id for item in movements), 1)
		self.assertEqual(sum(item['product_id'] == paired_transfer.product_id for item in movements), 1)
		legacy_event = next(item for item in movements if item['product_id'] == legacy_transfer.product_id)
		self.assertEqual(legacy_event['source'], 'Stock transfer')

	def test_stock_activity_shows_sold_quantity_not_pos_stock_snapshot_balance(self):
		from django.utils import timezone

		StockMovement.objects.create(
			branch='BranchA', product_id=1009, product_name='Sold product',
			movement_type='maintained', quantity=20, source='pos_stock_snapshot',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1009, product_name='Sold product',
			movement_type='sold', quantity=2, source='POS sales',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1009, product_name='Sold product',
			movement_type='maintained', quantity=17, source='pos_stock_snapshot',
		)

		response = self.client.get('/api/stock/movements/', {
			'branch': 'BranchA', 'date': timezone.localdate().isoformat(),
		})
		movements = response.json()['movements']

		self.assertEqual(response.status_code, 200)
		inferred_sale = next(item for item in movements if item['source'] == 'POS stock sync')
		self.assertEqual(len(movements), 2)
		self.assertEqual(inferred_sale['movement_type'], 'sold')
		self.assertEqual(inferred_sale['quantity'], '1')

	def test_stock_page_highlights_products_with_negative_movement_balance(self):
		response = self.client.get('/stock/')

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'negative-stock')
		self.assertContains(response, 'Negative movement')

	def test_stock_movements_can_be_filtered_by_date(self):
		from django.utils import timezone
		from datetime import timedelta

		today = StockMovement.objects.create(
			branch='BranchA', product_id=1001, product_name='Today Product',
			movement_type='received', quantity=1, source='sync',
		)
		yesterday = StockMovement.objects.create(
			branch='BranchA', product_id=1002, product_name='Yesterday Product',
			movement_type='received', quantity=2, source='sync',
		)
		StockMovement.objects.filter(pk=yesterday.pk).update(
			created_at=timezone.now() - timedelta(days=1),
		)

		response = self.client.get(f'/api/stock/movements/?branch=BranchA&date={timezone.localdate().isoformat()}')

		self.assertEqual(response.status_code, 200)
		self.assertEqual([movement['product_id'] for movement in response.json()['movements']], [today.product_id])

	def test_stock_movements_reject_invalid_timezone_offset(self):
		response = self.client.get('/api/stock/movements/?branch=BranchA&date=2026-09-25&timezone_offset=900')

		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['message'], 'Timezone offset is out of range.')

	def test_stock_movements_returns_only_twenty_newest_rows(self):
		for product_id in range(1, 26):
			StockMovement.objects.create(
				branch='BranchA', product_id=product_id, product_name=f'Product {product_id}',
				movement_type='received', quantity=1, source='sync',
			)

		response = self.client.get('/api/stock/movements/?branch=BranchA')

		self.assertEqual(response.status_code, 200)
		movements = response.json()['movements']
		self.assertEqual(len(movements), 20)

	def test_product_catalog_sync_is_disabled_and_preserves_case_variant_rows(self):
		ProductCatalog.objects.create(branch='YEUKAI', product_id=3979, available_quantity=10)
		ProductCatalog.objects.create(branch='yeukai', product_id=3979, available_quantity=12)

		response = self.client.post(
			'/api/products/sync/',
			data=json.dumps({'branch': 'YEUKAI', 'products': [{
				'product_id': 3979, 'product_name': 'Test Product', 'available_quantity': 7,
			}]}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 410)
		self.assertEqual(
			list(ProductCatalog.objects.filter(product_id=3979).order_by('branch').values_list('branch', 'available_quantity')),
			[('YEUKAI', 10), ('yeukai', 12)],
		)

	def test_product_movement_history_filters_product_and_date(self):
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='received', quantity=12, source='transfer-admin',
		)

		response = self.client.get('/api/stock/movements/history/?branch=BranchA&product=999&from=2020-01-01&to=2099-12-31')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(len(response.json()['movements']), 1)
		self.assertEqual(response.json()['movements'][0]['source'], 'transfer-admin')
		self.assertEqual(response.json()['movements'][0]['balance'], '12')

		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='sold', quantity=2, source='HP EliteBook',
		)
		sold_response = self.client.get('/api/stock/movements/history/?branch=BranchA&product=999&from=2020-01-01&to=2099-12-31')
		sold_movement = next(item for item in sold_response.json()['movements'] if item['movement_type'] == 'sold')
		self.assertEqual(sold_movement['source'], 'Sold')

	def test_product_movement_history_filters_exact_product_id(self):
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Duplicate Product',
			movement_type='received', quantity=4, source='selected product',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=1000, product_name='Duplicate Product',
			movement_type='received', quantity=9, source='same name different product',
		)

		response = self.client.get('/api/stock/movements/history/', {
			'branch': 'BranchA',
			'product_id': 999,
		})

		self.assertEqual(response.status_code, 200)
		self.assertEqual([item['product_id'] for item in response.json()['movements']], [999])

	def test_product_movement_history_rejects_invalid_date_range(self):
		response = self.client.get('/api/stock/movements/history/', {
			'branch': 'BranchA',
			'product_id': 999,
			'from': '2026-10-20',
			'to': '2026-10-01',
		})
		self.assertEqual(response.status_code, 400)

	def test_product_movement_history_adjustment_sets_balance(self):
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='received', quantity=12, source='transfer-admin',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='adjusted', quantity=5, source='Admin (stock take)',
		)
		StockMovement.objects.create(
			branch='BranchA', product_id=999, product_name='Test Product',
			movement_type='received', quantity=3, source='transfer-admin',
		)

		response = self.client.get('/api/stock/movements/history/?branch=BranchA&product=999&from=2020-01-01&to=2099-12-31')

		self.assertEqual(response.status_code, 200)
		self.assertEqual([item['balance'] for item in response.json()['movements']], ['8', '5', '12'])

	def test_product_movement_history_requires_branch(self):
		response = self.client.get('/api/stock/movements/history/')

		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['message'], 'Select a branch first.')

	def test_product_movement_history_requires_product(self):
		response = self.client.get('/api/stock/movements/history/?branch=BranchA')

		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['message'], 'Select a product first.')


class DeletionQueueTests(TestCase):
	def setUp(self):
		self.client.force_login(get_user_model().objects.create_user(
			username='operator', password='OperatorPass4182!'
		))

	def test_dashboard_counts_saved_pending_record(self):
		response = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-100', 'branch': 'Branch A'}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 202)
		self.assertEqual(self.client.get('/api/main-sync/').json()['pending_count'], 1)

	def test_dashboard_and_queue_are_not_cached(self):
		self.assertEqual(self.client.get('/').headers['Cache-Control'], 'no-store, no-cache, must-revalidate, max-age=0')
		self.assertEqual(self.client.get('/api/main-sync/').headers['Cache-Control'], 'no-store, no-cache, must-revalidate, max-age=0')

	def test_confirmation_moves_record_to_processed_count(self):
		response = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-200', 'branch': 'Branch A'}),
			content_type='application/json',
		)
		deletion_id = response.json()['deletion_id']

		response = self.client.post(
			'/api/confirm-deletion/',
			data=json.dumps({
				'deletion_id': deletion_id,
				'deleted_rows': 1,
				'branch': 'Branch A',
				'success': True,
			}),
			content_type='application/json',
		)

		self.assertEqual(response.status_code, 200)
		summary = self.client.get('/api/main-sync/').json()
		self.assertEqual(summary['pending_count'], 0)
		self.assertEqual(summary['processed_count'], 1)

	def test_pos_approval_keeps_web_cancellation_processing(self):
		deletion_id = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-APPROVAL', 'branch': 'Branch A'}),
			content_type='application/json',
		).json()['deletion_id']

		response = self.client.post(
			'/api/confirm-deletion/',
			data=json.dumps({
				'deletion_id': deletion_id,
				'deleted_rows': 1,
				'branch': 'Branch A',
				'approval_pending': True,
			}),
			content_type='application/json',
		)

		self.assertEqual(response.json()['status'], 'awaiting_approval')
		self.assertEqual(self.client.get('/api/cancellation-history/?invoice=INV-APPROVAL').json()['cancellations'][0]['status'], 'processing')

	def test_main_queue_includes_cancellation_and_sales_report_statuses(self):
		cancellation = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-QUEUE', 'branch': 'Branch A'}),
			content_type='application/json',
		).json()
		report = self.client.post(
			'/api/sales-report/',
			data=json.dumps({'report_date': '2026-09-25', 'branches': ['Branch A']}),
			content_type='application/json',
		).json()

		queue = self.client.get('/api/main-sync/').json()['queue']
		statuses = {(item['type'], item['id']): item['status'] for item in queue}
		self.assertEqual(statuses[('cancellation', cancellation['deletion_id'])], 'pending')
		self.assertEqual(statuses[('sales_report', report['reports'][0]['id'])], 'pending')

	def test_queue_shows_sent_and_printed_states(self):
		cancellation_id = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-SENT', 'branch': 'Branch A'}),
			content_type='application/json',
		).json()['deletion_id']
		report_id = self.client.post(
			'/api/sales-report/',
			data=json.dumps({'report_date': '2026-09-25', 'branches': ['Branch A']}),
			content_type='application/json',
		).json()['reports'][0]['id']

		self.client.get('/api/branch-sync/?branch=Branch A')
		self.client.post(
			'/api/sales-report/complete/',
			data=json.dumps({'report_id': report_id, 'success': True, 'row_count': 4, 'branch': 'Branch A'}),
			content_type='application/json',
		)

		queue = self.client.get('/api/main-sync/').json()['queue']
		statuses = {item['id']: item['status'] for item in queue}
		self.assertEqual(statuses[cancellation_id], 'processing')
		self.assertEqual(statuses[report_id], 'printed')

	def test_scheduled_report_is_only_released_to_selected_branch_when_due(self):
		scheduled_at = timezone.now() + timedelta(minutes=2)
		response = self.client.post(
			'/api/sales-report/',
			data=json.dumps({
				'report_date': '2026-09-25',
				'branches': ['Branch A'],
				'scheduled_at': scheduled_at.isoformat(),
			}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 202)
		report_id = response.json()['reports'][0]['id']
		self.assertEqual(SalesReportRequest.objects.get(pk=report_id).status, 'scheduled')
		self.assertEqual(self.client.get('/api/branch-sync/?branch=Branch A').json()['pending_reports'], [])

		SalesReportRequest.objects.filter(pk=report_id).update(scheduled_at=timezone.now() - timedelta(seconds=1))
		self.assertEqual(self.client.get('/api/branch-sync/?branch=Branch B').json()['pending_reports'], [])
		branch_a_reports = self.client.get('/api/branch-sync/?branch=Branch A').json()['pending_reports']
		self.assertEqual([report['id'] for report in branch_a_reports], [report_id])

	def test_daily_report_schedules_are_branch_specific_and_repeat_once_per_day(self):
		fixed_now = datetime(2026, 9, 26, 12, 1, tzinfo=datetime_timezone.utc)
		response = self.client.post(
			'/api/sales-report/schedules/',
			data=json.dumps({
				'schedules': [
					{'branch': 'Branch A', 'time': '12:00', 'timezone': 'UTC'},
					{'branch': 'Branch B', 'time': '12:02', 'timezone': 'UTC'},
				],
			}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(SalesReportSchedule.objects.count(), 2)

		with patch('loraApi.views.timezone.now', return_value=fixed_now):
			main_queue = self.client.get('/api/main-sync/').json()['queue']
			daily_reports = [item for item in main_queue if item['type'] == 'sales_report']
			self.assertEqual(len(daily_reports), 1)
			self.assertEqual(daily_reports[0]['branch'], 'Branch A')
			branch_b_reports = self.client.get('/api/branch-sync/?branch=Branch B').json()['pending_reports']
			self.assertEqual(branch_b_reports, [])
			branch_a_reports = self.client.get('/api/branch-sync/?branch=Branch A').json()['pending_reports']
			self.assertEqual(len(branch_a_reports), 1)
			self.assertEqual(branch_a_reports[0]['report_date'], '2026-09-26')
			self.assertEqual(self.client.get('/api/branch-sync/?branch=Branch A').json()['pending_reports'], [])
			main_queue = self.client.get('/api/main-sync/').json()['queue']
			daily_reports = [item for item in main_queue if item['type'] == 'sales_report']
			self.assertEqual(len(daily_reports), 1)
			self.assertEqual(SalesReportRequest.objects.filter(branch='Branch A', report_date=fixed_now.date()).count(), 1)

		with patch('loraApi.views.timezone.now', return_value=fixed_now + timedelta(days=1)):
			main_queue = self.client.get('/api/main-sync/').json()['queue']
			next_day_reports = [
				item for item in main_queue
				if item['type'] == 'sales_report' and item['branch'] == 'Branch A' and item['detail'] == '2026-09-27'
			]
		self.assertEqual(len(next_day_reports), 1)
		self.assertEqual(next_day_reports[0]['detail'], '2026-09-27')

	def test_history_returns_confirmed_invoices_newest_first(self):
		older = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-OLD', 'branch': 'Branch A'}),
			content_type='application/json',
		).json()['deletion_id']
		newer = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-NEW', 'branch': 'Branch B'}),
			content_type='application/json',
		).json()['deletion_id']

		for deletion_id, branch in [(older, 'Branch A'), (newer, 'Branch B')]:
			self.client.post(
				'/api/confirm-deletion/',
				data=json.dumps({'deletion_id': deletion_id, 'deleted_rows': 1, 'branch': branch}),
				content_type='application/json',
			)

		response = self.client.get('/api/cancellation-history/?branch=Branch')
		self.assertEqual(response.status_code, 200)
		self.assertEqual([item['invoice'] for item in response.json()['cancellations']], ['INV-NEW', 'INV-OLD'])

	def test_web_cancellation_appears_in_history_while_pending(self):
		self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-WEB-PENDING', 'branch': 'Branch A'}),
			content_type='application/json',
		)

		response = self.client.get('/api/cancellation-history/?invoice=INV-WEB-PENDING')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['count'], 1)
		self.assertEqual(response.json()['cancellations'][0]['status'], 'pending')

	def test_history_filters_by_invoice_and_returns_deleted_by(self):
		response = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-FILTER', 'branch': 'Branch C'}),
			content_type='application/json',
		)
		deletion_id = response.json()['deletion_id']
		self.client.post(
			'/api/confirm-deletion/',
			data=json.dumps({
				'deletion_id': deletion_id,
				'deleted_rows': 2,
				'branch': 'Branch C',
				'deleted_by': 'cashier-17',
			}),
			content_type='application/json',
		)

		response = self.client.get('/api/cancellation-history/?invoice=FILTER')
		self.assertEqual(response.json()['cancellations'][0]['deleted_by'], 'operator')


class AuthenticationTests(TestCase):
	def setUp(self):
		self.admin = get_user_model().objects.create_superuser(
			username='Admin', password='Tash1nga4182', email='admin@example.com'
		)

	def test_dashboard_requires_login(self):
		response = self.client.get('/')
		self.assertRedirects(response, '/login/?next=/')

	def test_admin_can_create_user_and_change_password(self):
		self.client.force_login(self.admin)
		response = self.client.post('/users/', {
			'action': 'create',
			'username': 'operator',
			'password1': 'OperatorPass4182!',
			'password2': 'OperatorPass4182!',
		})
		self.assertEqual(response.status_code, 200)
		operator = get_user_model().objects.get(username='operator')
		self.assertFalse(operator.is_superuser)

		response = self.client.post('/users/', {
			'action': 'change_password',
			'user_id': operator.pk,
			'new_password1': 'ChangedPass4182!',
			'new_password2': 'ChangedPass4182!',
		})
		self.assertEqual(response.status_code, 200)
		self.assertTrue(operator.__class__.objects.get(pk=operator.pk).check_password('ChangedPass4182!'))

		response = self.client.post('/users/', {'action': 'delete', 'user_id': operator.pk})
		self.assertEqual(response.status_code, 200)
		self.assertFalse(get_user_model().objects.filter(username='operator').exists())

	def test_user_accounts_save_without_reloading(self):
		self.client.force_login(self.admin)
		ajax = {'HTTP_X_REQUESTED_WITH': 'fetch'}
		response = self.client.post('/users/', {
			'action': 'create', 'username': 'cashup',
			'password1': 'OperatorPass4182!', 'password2': 'OperatorPass4182!',
		}, **ajax)
		self.assertEqual(response.status_code, 200)
		data = response.json()
		self.assertEqual(data['status'], 'ok')
		self.assertIn('cashup', [user['username'] for user in data['users']])
		self.assertTrue([user for user in data['users'] if user['username'] == 'Admin'][0]['is_me'])

		response = self.client.post('/users/', {
			'action': 'create', 'username': 'cashup2',
			'password1': 'OperatorPass4182!', 'password2': 'Different4182!',
		}, **ajax)
		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['status'], 'error')
		self.assertFalse(get_user_model().objects.filter(username='cashup2').exists())

		cashup = get_user_model().objects.get(username='cashup')
		response = self.client.post('/users/', {'action': 'delete', 'user_id': cashup.pk}, **ajax)
		self.assertEqual(response.json()['status'], 'ok')
		self.assertNotIn('cashup', [user['username'] for user in response.json()['users']])

	def test_web_cancellation_records_logged_in_username(self):
		self.client.force_login(self.admin)
		response = self.client.post(
			'/api/cancel-sale/',
			data=json.dumps({'invoice': 'INV-ACTOR', 'branch': 'Branch A'}),
			content_type='application/json',
		)
		from loraApi.models import DeletionRecord
		record = DeletionRecord.objects.get(deletion_id=response.json()['deletion_id'])
		self.assertEqual(record.deleted_by, 'Admin')

	def test_invalid_user_creation_shows_validation_reason(self):
		self.client.force_login(self.admin)
		response = self.client.post('/users/', {
			'action': 'create',
			'username': 'Admin',
			'password1': 'short',
			'password2': 'short',
		})
		self.assertContains(response, 'already exists')

	def test_state_restore_keeps_admin_credentials_and_admin_role(self):
		self.admin.is_superuser = False
		self.admin.is_staff = True
		self.admin.save(update_fields=['is_superuser', 'is_staff'])

		call_command('restore_seed_state')

		admin = get_user_model().objects.get(username='Admin')
		self.assertTrue(admin.check_password('@dm1n4182'))
		self.assertTrue(admin.is_superuser)
		self.assertIsNotNone(authenticate(username='Admin', password='@dm1n4182'))

	def test_admin_can_create_user_and_persist_to_state_file(self):
		self.client.force_login(self.admin)
		response = self.client.post('/users/', {
			'action': 'create',
			'username': 'cashier18',
			'password1': 'Cashier@Pass4182!',
			'password2': 'Cashier@Pass4182!',
		})
		self.assertEqual(response.status_code, 200)
		state = load_state()
		self.assertIn('cashier18', [entry['username'] for entry in state['users']])
		self.assertTrue(get_user_model().objects.get(username='cashier18').check_password('Cashier@Pass4182!'))

	def test_logout_requires_post_and_ends_session(self):
		self.client.force_login(self.admin)
		self.assertEqual(self.client.post('/logout/').status_code, 302)
		self.assertEqual(self.client.post('/logout/').url, '/login/')
		self.assertRedirects(self.client.get('/'), '/login/?next=/')


class BranchRestoreTests(TestCase):
	def setUp(self):
		self.admin = get_user_model().objects.create_superuser(username='restore-admin', password='RestorePass4182!')
		self.client.force_login(self.admin)
		ProductCatalog.objects.create(branch='WEST', product_id=701, product_name="KELLOGG'S", product_code='702', barcode='600', selling_price='2.50', tax_rate='15.00', available_quantity=24)
		ProductCatalog.objects.create(branch='WEST', product_id=703, product_name='Old Name', pending_product_name='Website Name', product_code='', selling_price='1.00', pending_price_update=True, pending_selling_price='1.20', available_quantity=3)
		ProductCatalog.objects.create(branch='WEST', product_id=705, product_name='Deleted Product', available_quantity=9)
		ProductCatalog.objects.create(branch='WEST', product_id=707, product_name='Still Being Created', pending_product_creation=True, available_quantity=0)
		ProductCatalog.objects.create(branch='VEES', product_id=701, product_name="KELLOGG'S", available_quantity=5)
		ProductCatalog.objects.create(branch='MAIN', product_id=701, product_name="KELLOGG'S", available_quantity=100)
		ProductDeletionRequest.objects.create(branch='WEST', product_id=705, status='completed')
		BranchHeartbeat.objects.create(branch='WEST', last_seen=timezone.now())

	def test_page_and_branch_list(self):
		page = self.client.get('/stock/restore/')
		self.assertContains(page, 'Branch restore')
		self.assertContains(page, 'Download restore script')
		self.assertContains(page, '/api/stock/restore/main-fallback.sql')

		branches = {item['branch']: item for item in self.client.get('/api/stock/restore/').json()['branches']}
		self.assertEqual(set(branches), {'VEES', 'WEST'})
		self.assertEqual(branches['WEST']['products'], 2)
		self.assertEqual(branches['WEST']['units'], '27')
		self.assertIsNotNone(branches['WEST']['last_seen'])

	def test_restore_script_has_the_branch_stock(self):
		response = self.client.get('/api/stock/restore/script/?branch=west')

		self.assertEqual(response.status_code, 200)
		self.assertIn('attachment; filename="restore_WEST_', response['Content-Disposition'])
		script = response.content.decode()
		self.assertIn("DECLARE @Branch varchar(50) = N'WEST';", script)
		self.assertIn('DECLARE @Apply bit = 1;', script)
		self.assertIn('DECLARE @CompanyId int = 412;', script)
		self.assertIn("(701, N'KELLOGG''S', N'702', N'600', 2.5, 15, 24)", script)
		# website rename and price win; empty code falls back to ProductID + 1 like the POS sync
		self.assertIn("(703, N'Website Name', N'704', N'', 1.2, 0, 3)", script)
		self.assertNotIn('Deleted Product', script)
		self.assertNotIn('Still Being Created', script)
		self.assertIn('Products:     2   (total units 27)', script)
		self.assertIn('IF @Apply = 1 COMMIT TRANSACTION; ELSE ROLLBACK TRANSACTION;', script)
		# uses the Quantum database's own company, not always 412
		self.assertIn('SELECT TOP (1) @CompanyId = companies.companyId FROM (', script)
		# POSViewer cannot add the same products halfway through (duplicate key)
		self.assertIn('FROM dbo.Products WITH (TABLOCKX, HOLDLOCK);', script)
		self.assertIn('WHERE NOT EXISTS (SELECT 1 FROM dbo.Products AS p WHERE p.ProductID = n.ProductID);', script)
		# rows older POSViewer versions saved under company 412 are moved to the right company
		self.assertIn('IF @CompanyId <> @OldPosCompanyId', script)

	def test_restore_script_puts_back_the_pos_users(self):
		from loraApi.models import BranchPosUser
		from loraApi.quantum_password import encrypt_quantum_password
		BranchPosUser.objects.create(branch='WEST', username='mary', real_name="Mary O'Neil", is_active=True, is_supervisor=True)
		BranchPosUser.objects.create(branch='WEST', username='boss', is_active=True, is_admin=True, is_all_branches=True)
		BranchPosUser.objects.create(branch='VEES', username='other', is_active=True)
		self.assertEqual({b['branch']: b['users'] for b in self.client.get('/api/stock/restore/').json()['branches']}, {'VEES': 1, 'WEST': 2})

		self.assertEqual(self.client.post('/api/stock/restore/script/', {'branch': 'WEST', 'user_password': ''}).status_code, 400)
		response = self.client.post('/api/stock/restore/script/', {'branch': 'WEST', 'user_password': 'Pass1234'})
		self.assertEqual(response.status_code, 200)
		script = response.content.decode()
		self.assertIn("('mary', 'Mary O''Neil', 0, 1, 1, '', 0)", script)
		self.assertIn("('boss', '', 1, 0, 1, '', 1)", script)
		self.assertNotIn("'other'", script)
		self.assertIn(f"(412, '{encrypt_quantum_password('Pass1234', 412)}')", script)
		self.assertNotIn('Pass1234', script)
		self.assertIn('POS users:    2', script)
		self.assertIn('INSERT INTO dbo.AC_AllowedPages', script)
		# a plain GET still gives the stock-only script
		self.assertNotIn('CREATE TABLE #RestoreUsers', self.client.get('/api/stock/restore/script/?branch=WEST').content.decode())

	def test_quantum_password_matches_dotnet(self):
		from loraApi.quantum_password import encrypt_quantum_password
		# values made with .NET Rfc2898DeriveBytes + Aes, as Quantum and POSViewer do
		self.assertEqual(encrypt_quantum_password('1234', 412), 'G1r2jq0S4e/K+6OTYb2pQQ==')
		self.assertEqual(encrypt_quantum_password('Tops12@34', 412), '/QGn5y1Fmt/hIdTXDsPDnicpSInAKwJ1BgAWqOavNhs=')
		self.assertEqual(encrypt_quantum_password('a', 7), '8OhQb9JNJuRT2cMpqYT8eA==')

	def test_large_branch_is_split_into_batches(self):
		ProductCatalog.objects.bulk_create([
			ProductCatalog(branch='BIG', product_id=20000 + index, product_name=f'Item {index}', available_quantity=1)
			for index in range(1001)
		])

		script = self.client.get('/api/stock/restore/script/?branch=BIG').content.decode()

		self.assertEqual(script.count('INSERT INTO #RestoreProducts'), 3)

	def test_restore_requires_a_known_branch_and_login(self):
		self.assertEqual(self.client.get('/api/stock/restore/script/').status_code, 400)
		self.assertEqual(self.client.get('/api/stock/restore/script/?branch=MAIN').status_code, 400)
		self.assertEqual(self.client.get('/api/stock/restore/script/?branch=NOWHERE').status_code, 404)
		self.client.logout()
		self.assertEqual(self.client.get('/api/stock/restore/script/?branch=WEST').status_code, 302)
		self.assertEqual(self.client.get('/stock/restore/').status_code, 302)

	def test_main_computer_fallback_matches_the_website_script(self):
		from loraApi.branch_restore import MAIN_FALLBACK_SQL, build_main_fallback_sql

		response = self.client.get('/api/stock/restore/main-fallback.sql')

		self.assertEqual(response.status_code, 200)
		on_disk = MAIN_FALLBACK_SQL.read_text(encoding='utf-8')  # read_text normalises line endings
		self.assertEqual(on_disk, build_main_fallback_sql(), 'regenerate loraApi/sql/restore_branch_from_main.sql')
		self.assertIn('dbo.BranchProductCatalog', on_disk)


class QueueCancelTests(TestCase):
	def setUp(self):
		admin = get_user_model().objects.create_superuser(username='queue-cancel-admin', password='QueueCancelPass4182!')
		self.client.force_login(admin)

	def cancel(self, item_type, item_id):
		return self.client.post('/api/queue/cancel/', data=json.dumps({'type': item_type, 'id': item_id}), content_type='application/json')

	def test_waiting_items_can_be_cancelled_and_are_not_sent(self):
		DeletionRecord.objects.create(deletion_id='RET1', branch='BranchA', invoice='1001', status='pending')
		SalesReportRequest.objects.create(request_id='REP1', branch='BranchA', report_date='2026-11-24', status='pending')
		InvoiceReprintRequest.objects.create(request_id='PRN1', branch='BranchA', invoice='1002', status='pending')
		queue = {item['id']: item for item in self.client.get('/api/main-sync/').json()['queue']}
		self.assertTrue(all(queue[key]['cancellable'] for key in ['RET1', 'REP1', 'PRN1']))

		for item_type, item_id in [('cancellation', 'RET1'), ('sales_report', 'REP1'), ('invoice_reprint', 'PRN1')]:
			self.assertEqual(self.cancel(item_type, item_id).status_code, 200)

		self.assertEqual(DeletionRecord.objects.get(pk='RET1').status, 'cancelled')
		self.assertEqual(SalesReportRequest.objects.get(pk='REP1').status, 'cancelled')
		self.assertEqual(InvoiceReprintRequest.objects.get(pk='PRN1').status, 'cancelled')
		branch = self.client.get('/api/branch-sync/?branch=BranchA').json()
		self.assertEqual(branch.get('pending_deletions'), [])
		self.assertEqual(branch.get('pending_reports'), [])
		queue = {item['id']: item for item in self.client.get('/api/main-sync/').json()['queue']}
		self.assertEqual(queue['RET1']['status'], 'cancelled')
		self.assertFalse(queue['PRN1']['cancellable'])

	def test_items_already_sent_cannot_be_cancelled(self):
		SalesReportRequest.objects.create(request_id='REP2', branch='BranchA', report_date='2026-11-24', status='processing')
		response = self.cancel('sales_report', 'REP2')
		self.assertEqual(response.status_code, 409)
		self.assertEqual(SalesReportRequest.objects.get(pk='REP2').status, 'processing')
		self.assertEqual(self.cancel('sales_report', 'missing').status_code, 404)
		self.assertEqual(self.cancel('other', 'REP2').status_code, 400)


class BranchVisibilitySettingsTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username='branch-settings-user', password='BranchSettingsPass4182!')
		self.client.force_login(self.user)
		for name in ['GWERU', 'Harare']:
			self.client.post(
				'/api/branches/',
				data=json.dumps({'branch': name, 'device_role': 'Branch PC'}),
				content_type='application/json',
			)

	def main_stock_branch_names(self):
		return [item['name'] for item in self.client.get('/api/branches/?scope=main_stock').json()['branches']]

	def test_settings_page_requires_login(self):
		self.assertEqual(self.client.get('/stock/settings/').status_code, 200)
		self.client.logout()
		self.assertRedirects(self.client.get('/stock/settings/'), '/login/?next=/stock/settings/')
		self.assertEqual(self.client.get('/api/branches/settings/').status_code, 302)

	def test_branches_are_shown_by_default_and_listed_in_settings(self):
		self.assertEqual(sorted(self.main_stock_branch_names()), ['GWERU', 'Harare'])
		branches = self.client.get('/api/branches/settings/').json()['branches']
		self.assertEqual([(item['name'], item['show_in_main_stock'], item['online']) for item in branches], [('GWERU', True, True), ('Harare', True, True)])

	def test_hidden_branch_is_removed_from_every_page_branch_list(self):
		response = self.client.post(
			'/api/branches/settings/',
			data=json.dumps({'branch': 'gweru', 'show_in_main_stock': False}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(self.main_stock_branch_names(), ['Harare'])
		self.assertEqual(self.client.get('/api/branches/?scope=main_stock').json()['hidden_branches'], ['gweru'])
		self.assertNotIn('GWERU', [item['name'] for item in self.client.get('/api/branches/').json()['branches']])

		self.client.post(
			'/api/branches/settings/',
			data=json.dumps({'branch': 'GWERU', 'show_in_main_stock': True}),
			content_type='application/json',
		)
		self.assertEqual(BranchVisibility.objects.count(), 1)
		self.assertEqual(sorted(self.main_stock_branch_names()), ['GWERU', 'Harare'])

	def test_settings_rejects_invalid_payload(self):
		response = self.client.post(
			'/api/branches/settings/',
			data=json.dumps({'branch': 'GWERU', 'show_in_main_stock': 'no'}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 400)


class TolerantStockSnapshotTests(TestCase):
	def test_fractional_and_invalid_rows_do_not_block_the_batch(self):
		response = self.client.post(
			'/api/stock/snapshot/',
			data=json.dumps({'branch': 'GWERU', 'products': [
				{'product_id': 501, 'product_name': 'Weighed sugar', 'available_quantity': '2.6'},
				{'product_id': 502, 'product_name': '', 'available_quantity': 4},
				{'product_id': 503, 'product_name': 'Bread', 'available_quantity': 'abc'},
				{'product_id': 504, 'product_name': 'Milk', 'available_quantity': 7},
			]}),
			content_type='application/json',
		)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()['skipped'], 2)
		self.assertEqual(ProductCatalog.objects.get(branch='GWERU', product_id=501).available_quantity, 3)
		self.assertEqual(ProductCatalog.objects.get(branch='GWERU', product_id=504).available_quantity, 7)
		self.assertFalse(ProductCatalog.objects.filter(product_id__in=[502, 503]).exists())


class BranchProductSharingTests(TestCase):
	def setUp(self):
		self.password = 'SharingPass4182!'
		self.user = get_user_model().objects.create_user(username='sharing-user', password=self.password)
		self.client.force_login(self.user)
		# Shared catalog first, then GWERU's own products copied out to the other branches.
		ProductCatalog.objects.create(branch='COMPLEX', product_id=10, product_name='Shared Bread', available_quantity=4)
		ProductCatalog.objects.create(branch='GWERU', product_id=10, product_name='Shared Bread', available_quantity=0)
		ProductCatalog.objects.create(branch='GWERU', product_id=20, product_name='Gweru Soap', available_quantity=7)
		ProductCatalog.objects.create(branch='GWERU', product_id=30, product_name='Gweru Rice', available_quantity=2)
		ProductCatalog.objects.create(branch='COMPLEX', product_id=20, product_name='Gweru Soap', available_quantity=0)
		ProductCatalog.objects.create(branch='WEST', product_id=20, product_name='Gweru Soap', available_quantity=0)
		ProductCatalog.objects.create(branch='COMPLEX', product_id=30, product_name='Gweru Rice', available_quantity=5)
		ProductCatalog.objects.create(branch='WEST', product_id=30, product_name='Gweru Rice', available_quantity=0)

	def set_sharing(self, branch, share):
		return self.client.post(
			'/api/branches/settings/',
			data=json.dumps({'branch': branch, 'share_products': share}),
			content_type='application/json',
		)

	def shared(self, path='/api/products/shared/'):
		return sorted(item['product_id'] for item in self.client.get(path).json()['products'])

	def take_back(self, action, password=None):
		body = {'branch': 'GWERU', 'action': action}
		if password is not None:
			body['password'] = password
		return self.client.post('/api/branches/settings/shared-products/', data=json.dumps(body), content_type='application/json')

	def test_non_sharing_branch_neither_gives_nor_receives(self):
		self.assertEqual(self.shared(), [10, 20, 30])
		self.assertEqual(self.set_sharing('gweru', False).json()['share_products'], False)
		# Products 20 and 30 are still listed by the other branches until they are taken back.
		self.assertEqual(self.shared(), [10, 20, 30])
		ProductCatalog.objects.exclude(branch='GWERU').filter(product_id__in=[20, 30]).delete()
		self.assertEqual(self.shared(), [10])
		# Website tax 0 = not reported yet: never sent back over the POS's own rate.
		self.assertEqual(self.shared('/api/products/shared/?branch=GWERU'), [])
		ProductCatalog.objects.filter(branch='GWERU').update(tax_rate=Decimal('15.5'))
		self.assertEqual(self.shared('/api/products/shared/?branch=GWERU'), [10, 20, 30])
		self.assertEqual(self.shared('/api/products/shared/?branch=COMPLEX'), [10])
		ProductCatalog.objects.create(branch='COMPLEX', product_id=40, product_name='Complex Only', tax_rate=Decimal('15.5'))
		self.assertEqual(self.shared('/api/products/shared/?branch=GWERU'), [10, 20, 30])

	def test_gweru_pos_tax_rate_is_shown_on_the_website(self):
		self.set_sharing('GWERU', False)
		response = self.client.post('/api/stock/snapshot/', data=json.dumps({'branch': 'GWERU', 'products': [
			{'product_id': 20, 'product_name': 'Gweru Soap', 'available_quantity': 7, 'tax_rate': '15.5'},
		]}), content_type='application/json')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(ProductCatalog.objects.get(branch='GWERU', product_id=20).tax_rate, Decimal('15.50'))

	def test_non_sharing_branch_still_gets_tax_rate_changes_for_its_own_products(self):
		self.set_sharing('GWERU', False)
		self.take_back('remove', self.password)
		response = self.client.post('/api/products/tax-rate/', data=json.dumps({
			'branch': 'GWERU', 'product_id': 20, 'tax_rate': '15.5',
		}), content_type='application/json')
		self.assertEqual(response.status_code, 200)
		products = {item['product_id']: item for item in self.client.get('/api/products/shared/?branch=GWERU').json()['products']}
		self.assertEqual(products[20]['tax_rate'], '15.50')
		self.assertNotIn(20, self.shared('/api/products/shared/?branch=COMPLEX'))

	def test_preview_picks_only_gweru_products_without_stock_elsewhere(self):
		data = self.take_back('preview').json()
		# 10 started at COMPLEX; 30 has stock at COMPLEX. Only 20 is GWERU's own.
		self.assertEqual(data['product_count'], 1)
		self.assertEqual(data['removal_count'], 2)
		self.assertEqual(data['branches'], [{'name': 'COMPLEX', 'count': 1}, {'name': 'WEST', 'count': 1}])
		self.assertFalse(BranchProductRemoval.objects.exists())

	def test_remove_needs_sharing_off_and_password(self):
		self.assertEqual(self.take_back('remove', self.password).status_code, 400)
		self.set_sharing('GWERU', False)
		self.assertEqual(self.take_back('remove', 'wrong').status_code, 403)
		self.assertEqual(self.take_back('remove', self.password).json()['queued'], 2)
		self.assertEqual(self.take_back('remove', self.password).json()['queued'], 0)

	def test_branch_pc_applies_removal_only_at_that_branch(self):
		self.set_sharing('GWERU', False)
		self.take_back('remove', self.password)
		self.assertEqual(self.client.get('/api/branch-sync/?branch=GWERU').json()['pending_product_deletions'], [])
		pending = self.client.get('/api/branch-sync/?branch=COMPLEX').json()['pending_product_deletions']
		self.assertEqual(len(pending), 1)
		self.assertLess(pending[0]['request_id'], 0)
		self.assertEqual(pending[0]['product_id'], 20)

		done = self.client.post('/api/products/delete/complete/', data=json.dumps({
			'branch': 'COMPLEX', 'request_id': pending[0]['request_id'], 'success': True,
		}), content_type='application/json')
		self.assertEqual(done.json()['removal_status'], 'completed')
		self.assertFalse(ProductCatalog.objects.filter(branch='COMPLEX', product_id=20).exists())
		self.assertTrue(ProductCatalog.objects.filter(branch='GWERU', product_id=20).exists())

		west = self.client.get('/api/branch-sync/?branch=WEST').json()['pending_product_deletions'][0]
		missing = self.client.post('/api/products/delete/complete/', data=json.dumps({
			'branch': 'WEST', 'request_id': west['request_id'], 'success': False,
			'error': 'Product 20 was not found in dbo.Products.',
		}), content_type='application/json')
		self.assertEqual(missing.json()['removal_status'], 'completed')
		self.assertEqual(self.client.get('/api/branch-sync/?branch=COMPLEX').json()['pending_product_deletions'], [])
		# Not a global deletion: GWERU's product is not listed as deleted.
		self.assertNotIn(20, [item['product_id'] for item in self.client.get('/api/products/deleted/').json()['products']])
		settings = {item['name']: item for item in self.client.get('/api/branches/settings/').json()['branches']}
		self.assertEqual(settings['GWERU']['removals'], {'pending': 0, 'completed': 2, 'failed': 0})
		self.assertFalse(settings['GWERU']['share_products'])
		self.assertTrue(settings['COMPLEX']['share_products'])


	def finish_removals(self, branch, success=True, error=''):
		for item in self.client.get(f'/api/branch-sync/?branch={branch}').json()['pending_product_deletions']:
			self.client.post('/api/products/delete/complete/', data=json.dumps({
				'branch': branch, 'request_id': item['request_id'], 'success': success, 'error': error,
			}), content_type='application/json')

	def main_pc_sends(self, branch, product_id, name):
		return self.client.post('/api/products/publish/', data=json.dumps({'products': [
			{'branch': branch, 'product_id': product_id, 'product_name': name, 'available_quantity': 0, 'selling_price': '1.00'},
		]}), content_type='application/json')

	def test_main_pc_cannot_bring_back_a_removed_product(self):
		self.set_sharing('GWERU', False)
		self.take_back('remove', self.password)
		self.finish_removals('COMPLEX')
		self.assertEqual(self.main_pc_sends('Complex', 20, 'Gweru Soap').status_code, 200)
		self.assertFalse(ProductCatalog.objects.filter(branch__iexact='COMPLEX', product_id=20).exists())
		# Other products, and the same product at its own branch, are still accepted.
		self.main_pc_sends('COMPLEX', 50, 'New Milk')
		self.main_pc_sends('GWERU', 20, 'Gweru Soap Big')
		self.assertTrue(ProductCatalog.objects.filter(branch='COMPLEX', product_id=50).exists())
		self.assertEqual(ProductCatalog.objects.get(branch='GWERU', product_id=20).product_name, 'Gweru Soap Big')

	def test_remove_again_clears_products_that_came_back(self):
		self.set_sharing('GWERU', False)
		self.take_back('remove', self.password)
		self.finish_removals('COMPLEX')
		ProductCatalog.objects.create(branch='COMPLEX', product_id=20, product_name='Gweru Soap', available_quantity=0)
		self.assertEqual(self.take_back('remove', self.password).json()['queued'], 1)
		self.finish_removals('COMPLEX')
		self.assertFalse(ProductCatalog.objects.filter(branch='COMPLEX', product_id=20).exists())

	def test_failed_removal_shows_why_and_can_be_retried(self):
		self.set_sharing('GWERU', False)
		self.take_back('remove', self.password)
		self.finish_removals('COMPLEX', success=False, error='Lock request time out period exceeded.')
		gweru = {item['name']: item for item in self.client.get('/api/branches/settings/').json()['branches']}['GWERU']
		self.assertEqual(gweru['removals']['failed'], 1)
		self.assertEqual(gweru['removal_errors'], [{'branch': 'COMPLEX', 'error': 'Lock request time out period exceeded.', 'count': 1}])
		self.assertEqual(self.take_back('remove', self.password).json()['queued'], 1)
		self.finish_removals('COMPLEX')
		self.assertEqual(BranchProductRemoval.objects.get(branch='COMPLEX').status, 'completed')

	def test_other_own_product_branches_are_left_alone(self):
		ProductCatalog.objects.create(branch='MVUMA', product_id=20, product_name='Mvuma Sugar', available_quantity=9)
		self.set_sharing('GWERU', False)
		self.set_sharing('MVUMA', False)
		names = [item['name'] for item in self.take_back('preview').json()['branches']]
		self.assertEqual(names, ['COMPLEX', 'WEST'])


class RestoreAtChosenBranchesTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username='restore-user', password='RestorePass4182!')
        self.client.force_login(user)
        BranchVisibility.objects.create(branch='MVUMA', share_products=False)
        ProductCatalog.objects.create(branch='MAIN', product_id=900, product_name='EGG CRATES', branch_confirmed=True)
        for branch, name, status in (
            ('MVUMA', 'EGG CRATES', 'completed'),
            ('WEST', 'EGG CRATES', 'completed'),
            ('SISK', 'EGG CRATES', 'pending'),
            ('GWERU', 'GWERU SOAP', 'completed'),
        ):
            ProductDeletionRequest.objects.create(
                branch=branch, product_id=900, product_name=name, selling_price=Decimal('4.00'),
                tax_rate=Decimal('15.5'), status=status,
            )

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type='application/json')

    def restore(self, branches):
        return self.post('/api/products/restore/', {'product_id': 900, 'branches': branches})

    def sync(self, branch):
        return self.client.get(f'/api/branch-sync/?branch={branch}').json()

    def shared(self, branch):
        return [item['product_id'] for item in self.client.get(f'/api/products/shared/?branch={branch}').json()['products']]

    def test_only_the_chosen_branch_gets_it_back(self):
        response = self.restore(['mvuma'])
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['branches'], ['MVUMA'])

        creations = self.sync('MVUMA')['pending_product_creations']
        self.assertEqual([(item['product_id'], item['product_name']) for item in creations], [(900, 'EGG CRATES')])
        for branch in ('WEST', 'SISK', 'GWERU'):
            self.assertEqual(self.sync(branch)['pending_product_creations'], [])
        done = self.post('/api/products/create/complete/', {'branch': 'MVUMA', 'product_id': 900, 'success': True})
        self.assertEqual(done.status_code, 200)

        self.assertEqual(self.shared('MVUMA'), [900])
        self.assertEqual(self.shared('WEST'), [])
        self.assertEqual(self.client.get('/api/products/shared/').json()['products'], [])
        rows = {row['branch']: row for row in self.client.get('/api/products/deleted/').json()['products']}
        self.assertFalse(rows['MVUMA']['kept_off'])
        self.assertTrue(rows['WEST']['kept_off'])
        self.assertEqual(rows['MVUMA']['restore_status'], 'restored')

    def test_branch_that_had_not_deleted_it_yet_still_does(self):
        self.restore(['MVUMA'])
        pending = self.sync('SISK')['pending_product_deletions']
        self.assertEqual([item['product_id'] for item in pending], [900])
        self.assertEqual(self.sync('WEST')['pending_product_deletions'], [])
        self.assertEqual(self.sync('MVUMA')['pending_product_deletions'], [])

    def test_each_branch_gets_back_its_own_product(self):
        self.restore(['MVUMA', 'GWERU'])
        self.assertEqual(self.sync('GWERU')['pending_product_creations'][0]['product_name'], 'GWERU SOAP')
        self.assertEqual(self.sync('MVUMA')['pending_product_creations'][0]['product_name'], 'EGG CRATES')

    def test_own_numbering_does_not_rename_the_main_product(self):
        ProductCatalog.objects.filter(branch='MAIN', product_id=900).update(product_name='MAIN BREAD')
        self.restore(['MVUMA'])
        self.post('/api/products/create/complete/', {'branch': 'MVUMA', 'product_id': 900, 'success': True})
        self.assertEqual(ProductCatalog.objects.get(branch='MAIN', product_id=900).product_name, 'MAIN BREAD')

    def test_restoring_everywhere_lifts_the_removals(self):
        self.restore(['MVUMA'])
        self.assertEqual(self.post('/api/products/restore/', {'product_id': 900}).status_code, 202)
        self.assertFalse(BranchProductRemoval.objects.filter(product_id=900).exists())

    def test_bad_branches_change_nothing(self):
        self.assertEqual(self.restore([]).status_code, 400)
        self.assertEqual(self.restore(['NOWHERE']).status_code, 400)
        self.assertFalse(BranchProductRemoval.objects.exists())
        self.assertFalse(ProductDeletionRequest.objects.filter(status='restored').exists())


class DeleteAtOwnNumberingBranchTests(TestCase):
    """MVUMA and GWERU keep their own products, so a number there can be another product."""

    def setUp(self):
        self.password = 'OwnNumberPass4182!'
        self.client.force_login(get_user_model().objects.create_user(username='own-number-user', password=self.password))
        for branch in ('MVUMA', 'GWERU'):
            BranchVisibility.objects.create(branch=branch, share_products=False)
        for branch, product_id, name in (
            ('MAIN', 4209, 'PREMIER MAHEU'), ('WEST', 4209, 'PREMIER MAHEU'), ('SISK', 4209, 'PREMIER MAHEU'),
            ('MVUMA', 4209, 'RAHA RICE 2KG'),
            ('MAIN', 52204, 'RAHA 5KG'), ('WEST', 52204, 'RAHA 5KG'), ('GWERU', 52204, 'Raha  5KG'),
            ('MAIN', 77, 'TOP JAM'), ('MVUMA', 77, 'TOP JAM'),
        ):
            ProductCatalog.objects.create(
                branch=branch, product_id=product_id, product_name=name, branch_confirmed=True,
                selling_price=Decimal('2.00'), tax_rate=Decimal('15.5'),
            )

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type='application/json')

    def delete(self, branch, product_id, **extra):
        return self.post('/api/products/delete/', {
            'branch': branch, 'product_id': product_id, 'password': self.password, **extra,
        })

    def pending(self, branch):
        return self.client.get(f'/api/branch-sync/?branch={branch}').json()['pending_product_deletions']

    def apply(self, branch):
        for item in self.pending(branch):
            self.assertEqual(self.post('/api/products/delete/complete/', {
                'branch': branch, 'request_id': item['request_id'], 'success': True,
            }).status_code, 200)

    def created(self, branch, product_id):
        self.assertEqual(self.post('/api/products/create/complete/', {
            'branch': branch, 'product_id': product_id, 'success': True,
        }).status_code, 200)

    def snapshot(self, branch, product_id, name):
        response = self.post('/api/stock/snapshot/', {'branch': branch, 'products': [
            {'product_id': product_id, 'product_name': name, 'available_quantity': 3},
        ]})
        self.assertEqual(response.status_code, 200)

    def inbox(self):
        return {(item['branch'], item['product_id']) for item in self.client.get('/api/products/inbox/').json()['products']}

    def shared(self, branch):
        return {item['product_id'] for item in self.client.get(f'/api/products/shared/?branch={branch}').json()['products']}

    def deleted_rows(self):
        return self.client.get('/api/products/deleted/').json()['products']

    def test_deleting_at_mvuma_reaches_only_mvuma(self):
        preview = self.delete('MVUMA', 4209, preview=True, password='').json()
        self.assertEqual((preview['branch_only'], preview['branches']), (True, ['MVUMA']))
        response = self.delete('MVUMA', 4209)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['branches'], ['MVUMA'])
        self.assertEqual(self.pending('WEST'), [])
        self.assertNotIn(('MVUMA', 4209), self.inbox())
        self.apply('MVUMA')
        for branch in ('WEST', 'SISK'):
            self.assertIn((branch, 4209), self.inbox())
            self.snapshot(branch, 4209, 'PREMIER MAHEU')
            self.assertEqual(self.pending(branch), [])
        self.assertIn(4209, self.shared('WEST'))
        self.assertTrue(ProductCatalog.objects.filter(branch='MAIN', product_id=4209).exists())
        summary = self.client.get('/api/stock/summary/?branch=WEST').json()
        self.assertIn(4209, [item['product_id'] for item in summary['products']])

    def test_deleting_elsewhere_leaves_mvumas_different_product(self):
        preview = self.delete('WEST', 4209, preview=True, password='').json()
        self.assertEqual(preview['branches'], ['SISK', 'WEST'])
        self.assertEqual(preview['left_alone'], [{'branch': 'MVUMA', 'product_name': 'RAHA RICE 2KG'}])
        self.assertFalse(ProductDeletionRequest.objects.exists())
        self.assertEqual(self.delete('WEST', 4209, password='wrong').status_code, 403)

        self.assertEqual(self.delete('WEST', 4209).json()['branches'], ['SISK', 'WEST'])
        self.snapshot('MVUMA', 4209, 'RAHA RICE 2KG')
        self.assertEqual(self.pending('MVUMA'), [])
        self.assertIn(('MVUMA', 4209), self.inbox())
        self.assertNotIn(('SISK', 4209), self.inbox())
        self.assertIn(4209, self.shared('MVUMA'))
        self.assertNotIn(4209, self.shared('WEST'))
        # A sharing branch that still has it is told again, as before.
        self.apply('SISK')
        ProductDeletionRequest.objects.filter(branch='SISK').update(updated_at=timezone.now() - timedelta(hours=1))
        self.snapshot('SISK', 4209, 'PREMIER MAHEU')
        self.assertEqual([item['product_id'] for item in self.pending('SISK')], [4209])

    def test_the_same_product_at_gweru_is_still_deleted_with_the_rest(self):
        self.assertEqual(self.delete('WEST', 52204).json()['branches'], ['GWERU', 'WEST'])

    def test_both_products_with_one_number_are_deleted_and_restored_apart(self):
        self.assertEqual(self.delete('MVUMA', 4209).status_code, 202)
        self.assertEqual(self.delete('MVUMA', 4209).status_code, 409)
        self.assertEqual(self.delete('WEST', 4209).status_code, 202)
        for branch in ('MVUMA', 'WEST', 'SISK'):
            self.apply(branch)
        self.assertEqual(
            {(row['branch'], row['scope']) for row in self.deleted_rows()},
            {('MVUMA', 'mvuma'), ('WEST', ''), ('SISK', '')},
        )

        restored = self.post('/api/products/restore/', {'product_id': 4209, 'branches': ['MVUMA']})
        self.assertEqual(restored.json()['product_name'], 'RAHA RICE 2KG')
        self.created('MVUMA', 4209)
        self.assertIn(('MVUMA', 4209), self.inbox())
        self.assertNotIn(('WEST', 4209), self.inbox())
        self.assertEqual(
            {row['branch']: row['restore_status'] for row in self.deleted_rows()},
            {'MVUMA': 'restored', 'WEST': 'not_restored', 'SISK': 'not_restored'},
        )

        self.assertEqual(self.post('/api/products/restore/', {'product_id': 4209}).status_code, 202)
        mvuma = ProductCatalog.objects.get(branch='MVUMA', product_id=4209)
        self.assertEqual((mvuma.product_name, mvuma.pending_product_creation), ('RAHA RICE 2KG', False))

    def test_restoring_the_others_leaves_mvumas_deletion(self):
        self.delete('MVUMA', 4209)
        self.delete('WEST', 4209)
        for branch in ('MVUMA', 'WEST', 'SISK'):
            self.apply(branch)
        self.post('/api/products/restore/', {'product_id': 4209, 'branches': ['WEST', 'SISK']})
        self.assertEqual(ProductDeletionRequest.objects.get(branch='MVUMA').status, 'completed')
        for branch in ('WEST', 'SISK'):
            self.created(branch, 4209)
        self.assertIn(4209, self.shared('WEST'))

    def test_product_only_mvuma_had_leaves_main_too(self):
        self.delete('MVUMA', 77)
        self.apply('MVUMA')
        self.assertFalse(ProductCatalog.objects.filter(product_id=77).exists())
        self.post('/api/products/restore/', {'product_id': 77, 'branches': ['MVUMA']})
        self.created('MVUMA', 77)
        self.assertTrue(ProductCatalog.objects.filter(branch='MAIN', product_id=77).exists())

    def test_still_active_at_mvuma_is_sent_again_only_for_the_same_name(self):
        self.delete('MVUMA', 4209)
        self.apply('MVUMA')
        ProductDeletionRequest.objects.update(updated_at=timezone.now() - timedelta(hours=1))
        self.snapshot('MVUMA', 4209, 'SOMETHING ELSE')
        self.assertEqual(self.pending('MVUMA'), [])
        self.snapshot('MVUMA', 4209, 'RAHA RICE 2KG')
        self.assertEqual(len(self.pending('MVUMA')), 1)
        self.assertTrue(ProductDeletionRequest.objects.get(status='pending').branch_only)
        self.assertEqual(self.client.get('/api/products/deleted/').json()['still_active'][0]['scope'], 'mvuma')

    def test_turning_sharing_back_on_does_not_spread_the_deletion(self):
        self.delete('MVUMA', 4209)
        self.apply('MVUMA')
        BranchVisibility.objects.filter(branch='MVUMA').update(share_products=True)
        self.assertIn(('WEST', 4209), self.inbox())
        self.assertIn(4209, self.shared('WEST'))


class ProductCaseLinkTests(TestCase):
	def setUp(self):
		from loraApi.models import BranchCaseSetting, ProductCaseLink
		self.BranchCaseSetting = BranchCaseSetting
		self.ProductCaseLink = ProductCaseLink
		admin = get_user_model().objects.create_superuser(username='case-admin', password='CaseLinkPass4182!')
		self.client.force_login(admin)
		ProductCatalog.objects.create(branch='MAIN', product_id=10, product_name='Coke 300ml Case')
		ProductCatalog.objects.create(branch='MAIN', product_id=11, product_name='Coke 300ml')
		ProductCatalog.objects.create(branch='BranchA', product_id=12, product_name='Fanta 300ml')

	def post(self, body):
		return self.client.post('/api/products/case-links/', data=json.dumps(body), content_type='application/json')

	def test_page_renders(self):
		response = self.client.get('/products/case-links/')
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'Parent and child products')

	def test_search_finds_products_across_branches_once(self):
		ProductCatalog.objects.create(branch='BranchB', product_id=11, product_name='Coke 300ml')
		products = self.client.get('/api/products/case-links/?q=300ml').json()['products']
		self.assertEqual(sorted(item['product_id'] for item in products), [10, 11, 12])

	def test_set_link_is_served_to_branches_and_validated(self):
		response = self.post({'child_product_id': 11, 'parent_product_id': 10, 'case_qty': 24})
		self.assertEqual(response.status_code, 200)
		link = self.ProductCaseLink.objects.get(child_product_id=11)
		self.assertEqual((link.parent_product_id, link.case_qty, link.parent_name, link.updated_by), (10, 24, 'Coke 300ml Case', 'case-admin'))

		links = self.client.get('/api/products/case-links/branch/').json()['links']
		self.assertEqual(links[0]['child_product_id'], 11)
		self.assertEqual(links[0]['case_qty'], 24)

		self.assertEqual(self.post({'child_product_id': 11, 'parent_product_id': 11, 'case_qty': 2}).status_code, 400)
		self.assertEqual(self.post({'child_product_id': 12, 'parent_product_id': 10, 'case_qty': 0}).status_code, 400)
		# Loop: 10 is already the parent of 11, so 11 cannot become the parent of 10.
		self.assertEqual(self.post({'child_product_id': 10, 'parent_product_id': 11, 'case_qty': 2}).status_code, 400)

	def test_children_of_one_parent_share_the_case_quantity(self):
		self.post({'child_product_id': 11, 'parent_product_id': 10, 'case_qty': 24})
		response = self.post({'child_product_id': 12, 'parent_product_id': 10, 'case_qty': 12})
		self.assertEqual(response.json()['siblings_updated'], 1)
		self.assertEqual(self.ProductCaseLink.objects.get(child_product_id=11).case_qty, 12)

	def test_branch_reports_show_applied_and_branch_only_links(self):
		self.post({'child_product_id': 11, 'parent_product_id': 10, 'case_qty': 24})
		report = lambda branch, products: self.client.post(
			'/api/products/case-links/report/',
			data=json.dumps({'branch': branch, 'products': products}),
			content_type='application/json',
		)
		self.assertEqual(report('BranchA', [
			{'product_id': 10, 'product_name': 'Coke 300ml Case', 'is_case': 1, 'case_qty': 24, 'parent_product_id': 0},
			{'product_id': 11, 'product_name': 'Coke 300ml', 'is_case': 0, 'case_qty': 0, 'parent_product_id': 10},
			{'product_id': 20, 'product_name': 'Sugar 2kg Bale', 'is_case': 1, 'case_qty': 10, 'parent_product_id': 0},
			{'product_id': 21, 'product_name': 'Sugar 2kg', 'is_case': 0, 'case_qty': 0, 'parent_product_id': 20},
		]).status_code, 200)
		report('BranchB', [])

		data = self.client.get('/api/products/case-links/').json()
		links = {item['child_product_id']: item for item in data['links']}
		self.assertEqual(links[11]['source'], 'lora')
		self.assertEqual(links[11]['branches']['BranchA']['state'], 'applied')
		self.assertEqual(links[11]['branches']['BranchB']['state'], 'missing')
		self.assertEqual(links[21]['source'], 'branch')
		self.assertEqual((links[21]['parent_product_id'], links[21]['case_qty'], links[21]['parent_name']), (20, 10, 'Sugar 2kg Bale'))

		# A new report replaces the old one for that branch.
		report('BranchA', [])
		self.assertEqual(self.BranchCaseSetting.objects.filter(branch='BranchA').count(), 0)

	def test_remove_is_sent_to_branches(self):
		self.post({'child_product_id': 11, 'parent_product_id': 10, 'case_qty': 24})
		self.assertEqual(self.post({'action': 'remove', 'child_product_id': 11}).status_code, 200)
		links = self.client.get('/api/products/case-links/branch/').json()['links']
		self.assertTrue(links[0]['removed'])
		self.assertEqual(self.client.get('/api/products/case-links/').json()['links'], [])


class PosUserManagementTests(TestCase):
	def setUp(self):
		from loraApi.models import BranchPosUser, PosUserCommand
		self.BranchPosUser = BranchPosUser
		self.PosUserCommand = PosUserCommand
		self.admin = get_user_model().objects.create_superuser(username='pos-admin', password='PosUsersPass4182!')
		self.client.force_login(self.admin)
		self.keys = {}
		for branch in ['BranchA', 'BranchB']:
			BranchHeartbeat.objects.create(branch=branch, last_seen=timezone.now())
			self.keys[branch] = self.client.post('/api/branches/key/', data=json.dumps({'branch': branch}), content_type='application/json').json()['key']
		self.report('BranchA', [{'username': 'mary', 'real_name': 'Mary M', 'is_active': True, 'is_supervisor': True}], [
			{'username': 'mary', 'shift_name': 'Day', 'shift_date': int(timezone.localdate().strftime('%Y%m%d')), 'start_time': 800, 'end_time': 0, 'is_closed': False},
		])
		self.report('BranchB', [], [])

	def report(self, branch, users, shifts):
		return self.client.post('/api/pos-users/branch/report/', data=json.dumps({'branch': branch, 'users': users, 'shifts': shifts}), content_type='application/json', HTTP_X_LORA_BRANCH_KEY=self.keys[branch])

	def post(self, body):
		return self.client.post('/api/pos-users/', data=json.dumps(body), content_type='application/json')

	def branch_commands(self, branch):
		return self.client.get(f'/api/pos-users/branch/?branch={branch}', HTTP_X_LORA_BRANCH_KEY=self.keys[branch]).json()['commands']

	def test_older_shifts_are_kept_and_can_be_looked_up_by_day(self):
		from loraApi.models import BranchShift
		old_day = int((timezone.localdate() - timedelta(days=20)).strftime('%Y%m%d'))
		BranchShift.objects.create(branch='BranchA', username='mary', shift_name='Day', shift_date=old_day, start_time=730, end_time=1700, is_closed=True)
		today = int(timezone.localdate().strftime('%Y%m%d'))
		self.report('BranchA', [{'username': 'mary', 'real_name': 'Mary M', 'is_active': True}], [
			{'username': 'mary', 'shift_name': 'Night', 'shift_date': today, 'start_time': 1800, 'end_time': 0, 'is_closed': False},
		])
		self.assertEqual(sorted(BranchShift.objects.filter(branch='BranchA').values_list('shift_name', flat=True)), ['Day', 'Night'])
		self.assertNotIn(old_day, [shift['shift_date'] for shift in self.client.get('/api/pos-users/').json()['shifts']])
		shifts = self.client.get(f'/api/pos-users/?logged_date={old_day}').json()['shifts']
		self.assertIn((old_day, 'BranchA', 730, 1700), [(s['shift_date'], s['branch'], s['start_time'], s['end_time']) for s in shifts])

	def midnight_setup(self):
		from zoneinfo import ZoneInfo
		local = timezone.now().astimezone(ZoneInfo('Africa/Harare')).date()
		old = int((local - timedelta(days=3)).strftime('%Y%m%d'))
		today = int(local.strftime('%Y%m%d'))
		self.report('BranchA', [
			{'username': 'mary', 'is_active': True},
			{'username': 'boss', 'is_active': True, 'is_admin': True},
		], [
			{'username': 'mary', 'shift_name': 'Day', 'shift_date': old, 'start_time': 800, 'end_time': 0, 'is_closed': False},
			{'username': 'boss', 'shift_name': 'Day', 'shift_date': old, 'start_time': 800, 'end_time': 0, 'is_closed': False},
			{'username': 'mary', 'shift_name': 'Night', 'shift_date': today, 'start_time': 900, 'end_time': 0, 'is_closed': False},
		])
		return old

	def test_shifts_are_not_closed_at_midnight(self):
		self.midnight_setup()
		self.assertFalse([c for c in self.branch_commands('BranchA') if c['action'] == 'close_shift'])
		self.assertFalse(self.PosUserCommand.objects.filter(action='close_shift').exists())

	def test_a_waiting_midnight_close_is_dropped(self):
		self.midnight_setup()
		self.PosUserCommand.objects.create(
			command_id='old-midnight', branch='BranchA', action='close_shift', username='mary',
			payload='{}', status='pending', created_by='Lora (midnight close)',
		)
		self.assertFalse([c for c in self.branch_commands('BranchA') if c['action'] == 'close_shift'])
		self.assertEqual(self.PosUserCommand.objects.get(command_id='old-midnight').status, 'cancelled')

	def test_closed_and_open_shifts_are_all_listed(self):
		old = self.midnight_setup()
		self.report('BranchA', [{'username': 'mary', 'is_active': True}, {'username': 'boss', 'is_active': True, 'is_admin': True}], [
			{'username': 'mary', 'shift_name': 'Day', 'shift_date': old, 'start_time': 800, 'end_time': 1700, 'is_closed': True},
			{'username': 'boss', 'shift_name': 'Day', 'shift_date': old, 'start_time': 800, 'end_time': 0, 'is_closed': False},
		])
		shifts = {s['username']: s['is_closed'] for s in self.client.get('/api/pos-users/').json()['shifts']}
		self.assertEqual(shifts, {'mary': True, 'boss': False})

	def test_page_is_admin_only(self):
		self.assertEqual(self.client.get('/pos-users/').status_code, 200)
		staff = get_user_model().objects.create_user(username='clerk', password='ClerkPass4182!')
		self.client.force_login(staff)
		self.assertEqual(self.client.get('/pos-users/').status_code, 302)
		self.assertEqual(self.client.get('/api/pos-users/').status_code, 302)

	def test_removing_a_role_shows_even_if_a_blocked_branch_still_has_it(self):
		def mary():
			return next(u for u in self.client.get('/api/pos-users/').json()['users'] if u['username'] == 'mary')
		self.report('BranchB', [{'username': 'mary', 'real_name': 'Mary M', 'is_active': False, 'is_admin': True, 'is_supervisor': True}], [])
		self.assertEqual((mary()['is_admin'], mary()['is_supervisor']), (False, True))
		self.assertEqual(self.post({'action': 'save_user', 'username': 'mary', 'real_name': 'Mary M', 'is_admin': False, 'is_supervisor': False, 'branches': ['BranchA']}).status_code, 200)
		self.assertEqual((mary()['is_admin'], mary()['is_supervisor']), (False, False))
		self.report('BranchA', [{'username': 'mary', 'real_name': 'Mary M', 'is_active': True}], [])
		self.PosUserCommand.objects.filter(status='pending').update(status='completed')
		self.assertEqual((mary()['is_admin'], mary()['is_supervisor']), (False, False))

	def test_listing_shows_users_access_and_shifts(self):
		data = self.client.get('/api/pos-users/').json()
		self.assertEqual([branch['name'] for branch in data['branches']], ['BranchA', 'BranchB'])
		mary = data['users'][0]
		self.assertEqual((mary['username'], mary['is_supervisor']), ('mary', True))
		self.assertEqual(mary['branches']['BranchA']['state'], 'active')
		self.assertNotIn('BranchB', mary['branches'])
		self.assertEqual(data['shifts'][0]['shift_name'], 'Day')

	def test_adding_a_branch_needs_a_password_and_password_is_wiped_after(self):
		response = self.post({'action': 'save_user', 'username': 'mary', 'real_name': 'Mary M', 'is_supervisor': True, 'branches': ['BranchA', 'BranchB']})
		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()['needs_password'], ['BranchB'])

		response = self.post({'action': 'save_user', 'username': 'mary', 'real_name': 'Mary M', 'is_supervisor': True, 'branches': ['BranchA', 'BranchB'], 'password': 'secret1'})
		self.assertEqual(response.status_code, 200)
		commands = self.branch_commands('BranchB')
		self.assertEqual((commands[0]['action'], commands[0]['password'], commands[0]['is_supervisor']), ('save_user', 'secret1', True))

		listing = self.client.get('/api/pos-users/').json()
		self.assertEqual(listing['users'][0]['branches']['BranchB']['pending'], 'allow')
		self.assertNotIn('secret1', json.dumps(listing))

		self.client.post('/api/pos-users/branch/complete/', data=json.dumps({'branch': 'BranchB', 'id': commands[0]['id'], 'success': True}), content_type='application/json', HTTP_X_LORA_BRANCH_KEY=self.keys['BranchB'])
		command = self.PosUserCommand.objects.get(command_id=commands[0]['id'])
		self.assertEqual(command.status, 'completed')
		self.assertNotIn('secret1', command.payload)
		self.assertEqual(self.branch_commands('BranchB'), [])

	def test_unticking_a_branch_blocks_the_user_there(self):
		response = self.post({'action': 'save_user', 'username': 'mary', 'real_name': 'Mary M', 'branches': []})
		self.assertEqual(response.json()['blocked'], ['BranchA'])
		self.assertEqual(self.branch_commands('BranchA')[0]['action'], 'deactivate_user')
		# Ticking it again replaces the pending block instead of sending both.
		self.post({'action': 'save_user', 'username': 'mary', 'real_name': 'Mary M', 'branches': ['BranchA']})
		self.assertEqual([command['action'] for command in self.branch_commands('BranchA')], ['save_user'])

	def test_password_change_and_shift_commands(self):
		self.assertEqual(self.post({'action': 'set_password', 'username': 'mary', 'password': 'abc', 'branches': ['BranchA']}).status_code, 400)
		self.assertEqual(self.post({'action': 'set_password', 'username': 'mary', 'password': 'abcd', 'branches': ['BranchA']}).status_code, 200)
		today = int(timezone.localdate().strftime('%Y%m%d'))
		self.assertEqual(self.post({'action': 'close_shift', 'username': 'mary', 'branch': 'BranchA', 'shift_name': 'Day', 'shift_date': today}).status_code, 200)
		self.assertEqual(self.post({'action': 'close_shift', 'username': 'mary', 'branch': 'Nowhere', 'shift_name': 'Day', 'shift_date': today}).status_code, 400)
		actions = {command['action']: command for command in self.branch_commands('BranchA')}
		self.assertEqual(actions['set_password']['password'], 'abcd')
		self.assertEqual((actions['close_shift']['shift_name'], actions['close_shift']['shift_date']), ('Day', today))

	def test_cancel_wipes_password(self):
		self.post({'action': 'set_password', 'username': 'mary', 'password': 'abcd', 'branches': ['BranchA']})
		command_id = self.branch_commands('BranchA')[0]['id']
		self.assertEqual(self.post({'action': 'cancel', 'command_id': command_id}).status_code, 200)
		command = self.PosUserCommand.objects.get(command_id=command_id)
		self.assertEqual(command.status, 'cancelled')
		self.assertNotIn('abcd', command.payload)

	def test_branch_endpoints_need_that_branchs_key(self):
		from loraApi.models import BranchApiKey
		self.post({'action': 'set_password', 'username': 'mary', 'password': 'abcd', 'branches': ['BranchA']})
		url = '/api/pos-users/branch/?branch=BranchA'
		self.assertEqual(self.client.get(url).status_code, 403)
		self.assertEqual(self.client.get(url, HTTP_X_LORA_BRANCH_KEY='wrong').status_code, 403)
		# Another branch's key does not open this branch's commands.
		self.assertEqual(self.client.get(url, HTTP_X_LORA_BRANCH_KEY=self.keys['BranchB']).status_code, 403)
		self.assertEqual(self.client.get(url, HTTP_X_LORA_BRANCH_KEY=self.keys['BranchA']).status_code, 200)
		# Only a hash is stored.
		self.assertNotEqual(BranchApiKey.objects.get(branch='BranchA').key_hash, self.keys['BranchA'])
		# Replacing the key stops the old one working.
		new_key = self.client.post('/api/branches/key/', data=json.dumps({'branch': 'BranchA'}), content_type='application/json').json()['key']
		self.assertEqual(self.client.get(url, HTTP_X_LORA_BRANCH_KEY=self.keys['BranchA']).status_code, 403)
		self.assertEqual(self.client.get(url, HTTP_X_LORA_BRANCH_KEY=new_key).status_code, 200)
		report = self.client.post('/api/pos-users/branch/report/', data=json.dumps({'branch': 'BranchA', 'users': [], 'shifts': []}), content_type='application/json')
		self.assertEqual(report.status_code, 403)

	def test_any_logged_in_user_can_create_keys(self):
		self.client.force_login(get_user_model().objects.create_user(username='clerk2', password='ClerkPass4182!'))
		response = self.client.post('/api/branches/key/', data=json.dumps({'branch': 'BranchA'}), content_type='application/json')
		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.json()['key'])
		self.client.logout()
		response = self.client.post('/api/branches/key/', data=json.dumps({'branch': 'BranchA'}), content_type='application/json')
		self.assertEqual(response.status_code, 302)

	def test_delete_user_queues_for_chosen_branches_and_replaces_pending_changes(self):
		self.post({'action': 'set_password', 'username': 'mary', 'password': 'abcd', 'branches': ['BranchA']})
		self.assertEqual(self.post({'action': 'delete_user', 'username': 'mary', 'branches': []}).status_code, 400)
		self.assertEqual(self.post({'action': 'delete_user', 'username': 'mary', 'branches': ['Nowhere']}).status_code, 400)
		self.assertEqual(self.post({'action': 'delete_user', 'username': 'mary', 'branches': ['BranchA']}).status_code, 200)
		commands = self.branch_commands('BranchA')
		self.assertEqual([command['action'] for command in commands], ['delete_user'])
		listing = self.client.get('/api/pos-users/').json()
		self.assertEqual(listing['users'][0]['branches']['BranchA']['pending'], 'delete')
		# Once the branch reports without her, she is gone from the list.
		self.client.post('/api/pos-users/branch/complete/', data=json.dumps({'branch': 'BranchA', 'id': commands[0]['id'], 'success': True}), content_type='application/json', HTTP_X_LORA_BRANCH_KEY=self.keys['BranchA'])
		self.report('BranchA', [], [])
		self.assertEqual(self.client.get('/api/pos-users/').json()['users'], [])


class SalesReportTests(TestCase):
	def setUp(self):
		from loraApi.models import BranchSalesDay, SalesReportPrint
		self.BranchSalesDay = BranchSalesDay
		self.SalesReportPrint = SalesReportPrint
		self.user = get_user_model().objects.create_user(username='reports-user', password='ReportsPass4182!')
		self.client.force_login(self.user)
		self.keys = {}
		for branch in ['Mini Market', 'MVUMA']:
			BranchHeartbeat.objects.create(branch=branch, last_seen=timezone.now())
			self.keys[branch] = self.client.post('/api/branches/key/', data=json.dumps({'branch': branch}), content_type='application/json').json()['key']
		self.day = {
			'branch': 'Mini Market', 'sale_date': '2026-12-23', 'receipts': 3,
			'cashiers': [
				{'cashier': 'Tendai', 'receipts': 1, 'returns_usd': '0', 'methods': [
					{'method': 'ZIG Cash', 'currency': 'ZIG', 'paid': '1067.5', 'usd': '30.5', 'tax_paid': '0', 'tax_usd': '0'},
				]},
				{'cashier': 'Anesu', 'receipts': 2, 'returns_usd': '-4.25', 'methods': [
					{'method': 'Cash', 'currency': 'USD', 'paid': '990.98', 'usd': '990.98', 'tax_paid': '12.5', 'tax_usd': '12.5'},
				]},
			],
			'cancelled': [{'invoice': '1001', 'part': True, 'cashier': 'Anesu', 'paid': '4.25', 'currency': 'USD'}],
		}

	def publish(self, body, key=None):
		extra = {'HTTP_X_LORA_BRANCH_KEY': key} if key else {}
		return self.client.post('/api/sales/day/', data=json.dumps(body), content_type='application/json', **extra)

	def test_receipt_lines_are_kept_and_shown_by_person_and_product(self):
		from loraApi.models import BranchSaleLine
		key = self.keys['Mini Market']
		lines = [
			{'invoice': '1001', 'cashier': 'Anesu', 'time': '0915', 'product_id': 11, 'product_name': 'Coke 500ml', 'quantity': '2', 'total_usd': '2.00', 'returned': False},
			{'invoice': '1001', 'cashier': 'Anesu', 'time': '0915', 'product_id': 12, 'product_name': 'Bread', 'quantity': '1', 'total_usd': '1.20', 'returned': False},
			{'invoice': '1002', 'cashier': 'Tendai', 'time': '1030', 'product_id': 11, 'product_name': 'Coke 500ml', 'quantity': '1', 'total_usd': '1.00', 'returned': True},
			{'invoice': '1003', 'cashier': 'Tendai', 'time': '1100', 'product_id': 13, 'product_name': 'Sugar 2kg', 'quantity': '1', 'total_usd': '3.50', 'returned': False},
		]
		self.assertEqual(self.publish({**self.day, 'lines': lines}, key).status_code, 200)
		self.assertEqual(BranchSaleLine.objects.count(), 4)
		# an older POSViewer sends no lines: what is there is kept; a resend replaces the day
		self.assertEqual(self.publish(self.day, key).status_code, 200)
		self.assertEqual(BranchSaleLine.objects.count(), 4)
		self.assertEqual(self.publish({**self.day, 'lines': lines}, key).status_code, 200)
		self.assertEqual(BranchSaleLine.objects.count(), 4)

		self.assertContains(self.client.get('/sales/products/'), 'Products sold')
		data = self.client.get('/api/sales/products/?branch=mini market&from=2026-12-23&to=2026-12-23').json()
		self.assertEqual({b['branch']: b['has_lines'] for b in data['branches']}, {'Mini Market': True})
		self.assertEqual(data['cashiers'], ['Anesu', 'Tendai'])
		people = {p['cashier']: p for p in data['people']}
		self.assertEqual((people['Anesu']['receipts'], people['Anesu']['total_usd']), (1, '3.20'))
		self.assertEqual((people['Tendai']['total_usd'], people['Tendai']['returns_usd']), ('2.50', '1.00'))
		self.assertEqual([r['invoice'] for r in data['receipts']], ['1003', '1002', '1001'])

		only = self.client.get('/api/sales/products/?branch=Mini Market&from=2026-12-23&cashier=anesu').json()
		self.assertEqual([r['invoice'] for r in only['receipts']], ['1001'])

		found = self.client.get('/api/sales/products/?branch=Mini Market&from=2026-12-23&q=coke').json()
		self.assertEqual([r['invoice'] for r in found['receipts']], ['1002', '1001'])
		self.assertEqual([p['name'] for p in found['products']], ['Coke 500ml'])
		self.assertEqual(found['products'][0]['quantity'], '1')  # 2 sold, 1 returned
		self.assertEqual(sorted(r['invoice'] for r in found['products'][0]['receipts']), ['1001', '1002'])
		self.assertEqual([l['match'] for l in found['receipts'][1]['lines']], [True, False])
		self.assertEqual(self.client.get('/api/sales/products/?branch=Mini Market&from=2026-01-01&to=2026-12-23').status_code, 400)

	def test_branch_needs_its_key_to_send_sales(self):
		self.assertEqual(self.publish(self.day).status_code, 403)
		self.assertEqual(self.publish(self.day, self.keys['MVUMA']).status_code, 403)
		self.assertEqual(self.publish(self.day, self.keys['Mini Market']).status_code, 200)

	def test_report_is_saved_replaced_and_built_like_the_till_report(self):
		self.publish(self.day, self.keys['Mini Market'])
		self.publish(self.day, self.keys['Mini Market'])
		self.assertEqual(self.BranchSalesDay.objects.count(), 1)
		data = self.client.get('/api/sales/reports/?date=2026-12-23').json()
		self.assertEqual(data['users'], ['Anesu', 'Tendai'])
		self.assertEqual(data['recent_dates'], ['2026-12-23'])
		report = data['reports'][0]
		texts = [line['text'] for line in report['lines']]
		self.assertEqual(texts[0], 'END-OF-DAY SALES REPORT')
		self.assertIn('Branch: Mini Market', texts)
		# Users in name order, paid amounts in their own currency, totals in USD.
		self.assertLess(texts.index('Anesu'), texts.index('Tendai'))
		self.assertIn('Cash: 990.98', texts)
		self.assertIn('ZIG Cash: 1,067.50 ZIG (USD 30.50)', texts)
		self.assertIn('Returns (already taken off): USD -4.25', texts)
		self.assertIn('All users total: USD 1,021.48', texts)
		self.assertIn('Total tax: USD 12.50', texts)
		self.assertIn('Total receipts: 3', texts)
		self.assertIn('1001 (part)  Anesu  4.25 USD', texts)
		self.assertEqual(report['total_usd'], '1,021.48')
		self.assertEqual([(item['user'], item['total_usd'], item['receipts']) for item in data['user_totals']], [('Anesu', '990.98', 2), ('Tendai', '30.50', 1)])
		self.assertEqual(data['user_totals'][1]['methods'], [{'method': 'ZIG Cash', 'amount': '1,067.50 ZIG (USD 30.50)'}])

	def test_one_user_report(self):
		self.publish(self.day, self.keys['Mini Market'])
		report = self.client.get('/api/sales/reports/?date=2026-12-23&user=tendai').json()['reports'][0]
		texts = [line['text'] for line in report['lines']]
		self.assertEqual(texts[0], 'USER SALES REPORT')
		self.assertIn('User: Tendai', texts)
		self.assertNotIn('Anesu', texts)
		self.assertIn('User total: USD 30.50', texts)
		self.assertIn('Total receipts: 1', texts)
		self.assertFalse(any('CANCELLED' in text for text in texts))

	def test_report_prints_at_the_chosen_branch_once(self):
		self.publish(self.day, self.keys['Mini Market'])
		response = self.client.post('/api/sales/reports/', data=json.dumps({'date': '2026-12-23', 'print_branch': 'MVUMA'}), content_type='application/json')
		self.assertEqual(response.status_code, 202)
		self.assertEqual(self.client.get('/api/sales/reports/print/branch/?branch=MVUMA').status_code, 403)
		self.assertEqual(self.client.get('/api/sales/reports/print/branch/?branch=Mini%20Market', HTTP_X_LORA_BRANCH_KEY=self.keys['Mini Market']).json()['jobs'], [])
		jobs = self.client.get('/api/sales/reports/print/branch/?branch=MVUMA', HTTP_X_LORA_BRANCH_KEY=self.keys['MVUMA']).json()['jobs']
		self.assertEqual(len(jobs), 1)
		self.assertEqual(jobs[0]['lines'][0]['text'], 'END-OF-DAY SALES REPORT')
		self.assertEqual(self.client.get('/api/sales/reports/print/branch/?branch=MVUMA', HTTP_X_LORA_BRANCH_KEY=self.keys['MVUMA']).json()['jobs'], [])
		self.client.post('/api/sales/reports/print/branch/complete/', data=json.dumps({'branch': 'MVUMA', 'id': jobs[0]['id'], 'success': True}), content_type='application/json', HTTP_X_LORA_BRANCH_KEY=self.keys['MVUMA'])
		self.assertEqual(self.SalesReportPrint.objects.get().status, 'printed')

	def test_print_needs_a_saved_report_and_a_printer_branch_with_a_key(self):
		self.assertEqual(self.client.post('/api/sales/reports/', data=json.dumps({'date': '2026-12-23', 'print_branch': 'MVUMA'}), content_type='application/json').status_code, 400)
		self.publish(self.day, self.keys['Mini Market'])
		self.assertEqual(self.client.post('/api/sales/reports/', data=json.dumps({'date': '2026-12-23', 'print_branch': 'Nowhere'}), content_type='application/json').status_code, 400)

	def test_page_needs_login(self):
		self.assertEqual(self.client.get('/sales/reports/').status_code, 200)
		self.client.logout()
		self.assertEqual(self.client.get('/sales/reports/').status_code, 302)


class HiddenBranchEverywhereTests(TestCase):
	def setUp(self):
		from loraApi.models import BranchPosUser, BranchSalesDay
		admin = get_user_model().objects.create_superuser(username='hide-admin', password='HidePass4182!')
		self.client.force_login(admin)
		now = timezone.now()
		for branch in ['Harare', 'OLDTEST']:
			BranchHeartbeat.objects.create(branch=branch, last_seen=now)
			ProductCatalog.objects.create(branch=branch, product_id=7, product_name='Bread', available_quantity=5, branch_confirmed=True)
			BranchPosUser.objects.create(branch=branch, username=f'user-{branch.lower()}')
			BranchSalesDay.objects.create(branch=branch, sale_date=timezone.localdate(), receipts=1, total_usd=10, cashiers=[{'cashier': 'Ann', 'receipts': 1, 'returns_usd': '0', 'methods': []}], updated_at=now)
		BranchVisibility.objects.create(branch='oldtest', show_in_main_stock=False)

	def test_hidden_branch_is_left_out_of_pages(self):
		self.assertEqual([item['name'] for item in self.client.get('/api/branches/').json()['branches']], ['Harare'])
		matrix = self.client.get('/api/stock/product-matrix/').json()
		self.assertEqual([item['name'] for item in matrix['branches']], ['Harare'])
		pos = self.client.get('/api/pos-users/').json()
		self.assertEqual([item['name'] for item in pos['branches']], ['Harare'])
		self.assertEqual([item['username'] for item in pos['users']], ['user-harare'])
		sales = self.client.get(f'/api/sales/reports/?date={timezone.localdate().isoformat()}').json()
		self.assertEqual([item['name'] for item in sales['branches']], ['Harare'])
		self.assertEqual([item['branch'] for item in sales['reports']], ['Harare'])
		self.assertEqual([item['branch'] for item in sales['user_totals']], ['Harare'])
		# The Settings page still lists it, so it can be shown again.
		settings_names = [item['name'] for item in self.client.get('/api/branches/settings/').json()['branches']]
		self.assertIn('OLDTEST', settings_names)


class SnapshotHistoryBalanceTests(TestCase):
	"""The movement history must always end on the balance the branch POS reports."""

	def setUp(self):
		from django.core.cache import cache
		cache.clear()
		self.product = ProductCatalog.objects.create(
			branch='WEST', product_id=4941, product_name='LOBELS BREAD 700G #B', available_quantity=13,
			pos_movement_date=timezone.localdate(), pos_sold_quantity=66, pos_received_quantity=50,
		)
		self.add('maintained', 17, 'pos_stock_snapshot')
		self.add('sold', 4, 'POS sales')

	def add(self, movement_type, quantity, source, product_id=4941):
		return StockMovement.objects.create(
			branch='WEST', product_id=product_id, product_name='P', movement_type=movement_type,
			quantity=quantity, source=source,
		)

	def snapshot(self, available, sold, received=50, product_id=4941):
		response = self.client.post('/api/stock/snapshot/', data=json.dumps({
			'branch': 'WEST', 'movement_date': timezone.localdate().isoformat(), 'products': [{
				'product_id': product_id, 'product_name': 'LOBELS BREAD 700G #B', 'available_quantity': available,
				'sold_quantity': sold, 'received_quantity': received,
			}],
		}), content_type='application/json')
		self.assertEqual(response.status_code, 200)

	def history(self, product_id=4941):
		balance, rows = 0, []
		for row in StockMovement.objects.filter(product_id=product_id).order_by('created_at', 'id'):
			quantity = int(row.quantity)
			balance = quantity if row.movement_type == 'maintained' else balance + (-quantity if row.movement_type == 'sold' else quantity)
			rows.append((row.movement_type, quantity, balance))
		return rows

	def test_sale_seen_before_its_movement_line_is_counted_once(self):
		self.snapshot(4, 66)  # balance already down, sale line not written yet
		self.assertEqual(self.history()[-1], ('maintained', 4, 4))
		self.snapshot(4, 75)
		self.assertEqual(self.history(), [('maintained', 17, 17), ('sold', 4, 13), ('sold', 9, 4)])

	def test_another_sale_before_the_late_line_arrives(self):
		self.snapshot(4, 66)
		self.snapshot(3, 76)
		self.assertEqual(self.history()[-2:], [('sold', 4, 13), ('sold', 10, 3)])

	def test_receipt_seen_before_its_movement_line_is_counted_once(self):
		self.snapshot(73, 66)
		self.snapshot(73, 66, received=110)
		self.assertEqual(self.history()[-2:], [('sold', 4, 13), ('received', 60, 73)])

	def test_real_correction_followed_by_a_sale_is_kept(self):
		self.snapshot(12, 66)  # a loaf broken into halves
		self.snapshot(11, 67)
		self.assertEqual(self.history()[-2:], [('maintained', 12, 12), ('sold', 1, 11)])

	def test_late_sale_with_a_broken_loaf_keeps_both(self):
		self.snapshot(3, 66)
		self.snapshot(3, 75)
		self.assertEqual(self.history()[-3:], [('sold', 4, 13), ('maintained', 12, 12), ('sold', 9, 3)])

	def test_half_loaf_sale_does_not_go_below_zero(self):
		ProductCatalog.objects.create(
			branch='WEST', product_id=4014, product_name='LOBELS HALF #B', available_quantity=0,
			pos_movement_date=timezone.localdate(), pos_sold_quantity=0, pos_received_quantity=0,
		)
		self.add('maintained', 0, 'pos_stock_snapshot', 4014)
		self.snapshot(1, 1, 0, 4014)
		self.assertEqual(self.history(4014)[-2:], [('maintained', 2, 2), ('sold', 1, 1)])

	def test_wrong_history_is_corrected_on_the_next_sale(self):
		self.add('sold', 9, 'POS sales')  # history says 4, POS says 13
		self.snapshot(12, 67)
		self.assertEqual(self.history()[-1], ('sold', 1, 12))

	def test_repair_command_fixes_old_double_counts(self):
		from io import StringIO
		from django.core.management import call_command

		early = self.add('maintained', 4, 'pos_stock_snapshot')
		self.add('sold', 9, 'POS sales')
		self.add('received', 70, 'Admin (transfer to WEST)')
		ProductCatalog.objects.filter(pk=self.product.pk).update(available_quantity=73)
		call_command('repair_movement_history', stdout=StringIO())
		self.assertEqual(self.history()[-1][2], 65)
		call_command('repair_movement_history', apply=True, stdout=StringIO())
		self.assertFalse(StockMovement.objects.filter(pk=early.pk).exists())
		self.assertEqual(self.history()[-3:], [('sold', 9, 4), ('received', 70, 74), ('maintained', 73, 73)])
		output = StringIO()
		call_command('repair_movement_history', apply=True, stdout=output)
		self.assertIn('0 double-counted line(s) removed, 0 balance(s) corrected', output.getvalue())

	def test_repair_command_keeps_real_corrections(self):
		from io import StringIO
		from django.core.management import call_command

		self.add('maintained', 12, 'pos_stock_snapshot')
		self.add('sold', 1, 'POS sales')
		ProductCatalog.objects.filter(pk=self.product.pk).update(available_quantity=11)
		call_command('repair_movement_history', apply=True, stdout=StringIO())
		self.assertEqual(self.history()[-2:], [('maintained', 12, 12), ('sold', 1, 11)])


class PosViewerUpdateTests(TestCase):
	def setUp(self):
		import tempfile
		self.folder = tempfile.mkdtemp()
		os.environ['LORA_POSVIEWER_UPDATES_DIR'] = self.folder
		self.admin = get_user_model().objects.create_superuser(username='update-admin', password='UpdatePass4182!')
		self.client.force_login(self.admin)
		BranchHeartbeat.objects.create(branch='WEST', last_seen=timezone.now())
		self.key = self.client.post('/api/branches/key/', data=json.dumps({'branch': 'WEST'}), content_type='application/json').json()['key']

	def tearDown(self):
		import shutil
		os.environ.pop('LORA_POSVIEWER_UPDATES_DIR', None)
		shutil.rmtree(self.folder, ignore_errors=True)

	def upload(self, version, data, sha=None, chunk=None):
		import hashlib
		from loraApi.views import POSVIEWER_UPLOAD_CHUNK
		chunk = chunk or POSVIEWER_UPLOAD_CHUNK
		sha = sha or hashlib.sha256(data).hexdigest()
		response = None
		for offset in range(0, len(data), chunk):
			response = self.client.post(f'/api/posviewer/updates/upload/?version={version}&offset={offset}&size={len(data)}&sha256={sha}', data=data[offset:offset + chunk], content_type='application/octet-stream')
			if response.status_code != 200:
				return response
		return response

	def branch(self, method='get', **body):
		url = '/api/posviewer/branch/update/?branch=WEST'
		if method == 'get':
			return self.client.get(url + f"&version={body.get('version', '1.58')}", HTTP_X_LORA_BRANCH_KEY=self.key).json()
		return self.client.post(url, data=json.dumps(body), content_type='application/json', HTTP_X_LORA_BRANCH_KEY=self.key)

	def state(self):
		return next(b for b in self.client.get('/api/posviewer/updates/').json()['branches'] if b['branch'] == 'WEST')

	def test_upload_update_progress_and_done(self):
		from loraApi.views import POSVIEWER_UPLOAD_CHUNK
		installer = os.urandom(POSVIEWER_UPLOAD_CHUNK * 2 + 1000)
		self.assertEqual(self.upload('1.59', installer, sha='0' * 64).status_code, 400)  # damaged file is refused
		response = self.upload('1.59', installer)
		self.assertEqual(response.json(), {'status': 'ok', 'received': len(installer), 'complete': True})
		self.assertEqual(self.client.get('/api/posviewer/updates/').json()['latest']['version'], '1.59')

		# the branch reports its version, nothing asked yet
		self.assertFalse(self.branch(version='1.58')['install'])
		self.assertEqual(self.state()['app_version'], '1.58')
		# click Update
		self.assertEqual(self.client.post('/api/posviewer/updates/', data=json.dumps({'action': 'update', 'branch': 'west'}), content_type='application/json').status_code, 200)
		self.assertEqual(self.state()['status'], 'requested')
		self.assertTrue(self.branch(version='1.58')['install'])
		# progress shows on the website
		self.branch('post', status='downloading', progress=45, message='16 of 35 MB')
		self.assertEqual((self.state()['status'], self.state()['progress']), ('downloading', 45))
		download = self.client.get('/api/posviewer/branch/download/?branch=WEST', HTTP_X_LORA_BRANCH_KEY=self.key)
		self.assertEqual(b''.join(download.streaming_content), installer)
		self.branch('post', status='installing')
		# the new version starts and reports itself: done
		self.assertFalse(self.branch(version='1.59')['install'])
		self.assertEqual((self.state()['status'], self.state()['up_to_date']), ('done', True))
		self.assertEqual(self.client.post('/api/posviewer/updates/', data=json.dumps({'action': 'update', 'branch': 'WEST'}), content_type='application/json').status_code, 409)

	def test_late_installing_report_does_not_block_the_next_update(self):
		press = lambda: self.client.post('/api/posviewer/updates/', data=json.dumps({'action': 'update', 'branch': 'WEST'}), content_type='application/json').status_code
		self.upload('1.61', b'one')
		self.assertEqual(press(), 200)
		self.assertTrue(self.branch(version='1.60')['install'])
		self.branch(version='1.61')  # finished on one PC
		self.branch('post', status='installing')  # reported late by another
		self.upload('1.62', b'two')
		self.assertEqual(self.state()['status'], 'installing')
		self.assertFalse(self.branch(version='1.61')['install'])
		self.assertEqual((self.state()['status'], self.state()['up_to_date']), ('done', False))
		self.assertEqual(press(), 200)
		self.assertTrue(self.branch(version='1.61')['install'])

	def test_only_admins_upload_and_branches_need_their_key(self):
		self.assertEqual(self.client.get('/api/posviewer/branch/update/?branch=WEST&version=1.58').status_code, 403)
		self.assertEqual(self.client.get('/api/posviewer/branch/download/?branch=WEST').status_code, 403)
		user = get_user_model().objects.create_user(username='plain-user', password='PlainPass4182!')
		self.client.force_login(user)
		self.assertEqual(self.upload('1.59', b'abc').status_code, 403)
		self.assertEqual(self.client.post('/api/posviewer/updates/', data=json.dumps({'action': 'update', 'branch': 'WEST'}), content_type='application/json').status_code, 403)
		self.assertContains(self.client.get('/stock/settings/'), 'POSViewer updates')

	def test_fiscal_app_updates_are_separate_from_posviewer(self):
		import hashlib
		from loraApi.models import PosViewerBranchUpdate
		def send(app, name, version, data):
			return self.client.post(f'/api/posviewer/updates/upload/?app={app}&filename={name}&version={version}&offset=0&size={len(data)}&sha256={hashlib.sha256(data).hexdigest()}', data=data, content_type='application/octet-stream')
		def ask(version):
			return self.client.get(f'/api/posviewer/branch/update/?app=fiscal&branch=WEST&version={version}', HTTP_X_LORA_BRANCH_KEY=self.key).json()
		def press():
			return self.client.post('/api/posviewer/updates/?app=fiscal', data=json.dumps({'action': 'update', 'branch': 'WEST'}), content_type='application/json').status_code
		def row():
			return next(b for b in self.client.get('/api/posviewer/updates/?app=fiscal').json()['branches'] if b['branch'] == 'WEST')

		# the wrong program's installer is refused on either panel
		self.assertEqual(send('fiscal', 'LoraPOSReturns-Setup-1.60.exe', '1.60', b'pos').status_code, 400)
		self.assertEqual(send('posviewer', 'LoraPOS-Setup-1.0.13-x64.exe', '1.0.13', b'fiscal').status_code, 400)
		self.assertEqual(send('other', 'LoraPOS-Setup-1.0.13-x64.exe', '1.0.13', b'fiscal').status_code, 400)
		# the same version number can exist for both apps
		self.assertEqual(send('posviewer', 'LoraPOSReturns-Setup-1.0.13.exe', '1.0.13', b'posviewer file').status_code, 200)
		self.assertEqual(send('fiscal', 'LoraPOS-Setup-1.0.13-x64.exe', '1.0.13', b'fiscal file').status_code, 200)

		# a branch without the app cannot be updated
		self.assertEqual(press(), 409)
		self.assertFalse(ask('')['install'])
		self.assertEqual((press(), row()['app_version']), (409, ''))
		self.assertFalse(ask('1.0.12')['install'])
		self.assertEqual(press(), 200)
		self.assertFalse(self.branch(version='1.0.12')['install'])  # POSViewer itself was not asked to update
		self.assertTrue(ask('1.0.12')['install'])
		# a second PC of the branch without the app changes nothing and installs nothing
		self.assertFalse(ask('')['install'])
		self.assertEqual(row()['app_version'], '1.0.12')
		download = self.client.get('/api/posviewer/branch/download/?app=fiscal&branch=WEST', HTTP_X_LORA_BRANCH_KEY=self.key)
		self.assertEqual(b''.join(download.streaming_content), b'fiscal file')
		self.assertIn('LoraPOS-Setup-1.0.13-x64.exe', download['Content-Disposition'])
		download = self.client.get('/api/posviewer/branch/download/?branch=WEST', HTTP_X_LORA_BRANCH_KEY=self.key)
		self.assertEqual(b''.join(download.streaming_content), b'posviewer file')
		self.assertFalse(ask('1.0.13')['install'])
		self.assertEqual((row()['status'], row()['up_to_date']), ('done', True))
		self.assertEqual(PosViewerBranchUpdate.objects.filter(branch='WEST').count(), 2)
		self.assertContains(self.client.get('/stock/settings/'), 'Lora Fiscalisation updates')


class FiscalReportTests(TestCase):
	@classmethod
	def setUpTestData(cls):
		from loraApi.models import BranchApiKey
		from loraApi.views import hash_branch_key
		cls.admin = get_user_model().objects.create_superuser(username='tax-admin', password='TaxReports4182!')
		for branch in ['BranchA', 'BranchB', 'BranchC']:
			BranchHeartbeat.objects.create(branch=branch, last_seen=timezone.now())
			BranchApiKey.objects.create(branch=branch, key_hash=hash_branch_key(f'key-{branch}'))

	def setUp(self):
		self.client.force_login(self.admin)

	def receipt(self, global_no, **changes):
		return {
			'global_no': global_no, 'date': '2026-11-11T11:56:46.000000', 'invoice_no': f'INV{global_no}', 'fiscal_day_no': 4,
			'receipt_id': 900 + global_no, 'type': 'FiscalInvoice', 'currency': 'USD', 'total': 11.55, 'device_unknown': False, 'pending': False,
			'taxes': [{'code': 'A', 'percent': 15.5, 'tax': 1.55, 'sales': 11.55}], 'payments': [{'method': 'Cash', 'amount': 11.55}], 'errors': [], **changes,
		}

	def upload(self, branch, device_id, receipts, key=None):
		return self.client.post('/api/fiscal/receipts/', data=json.dumps({
			'branch': branch, 'device': {'id': device_id, 'taxpayer_name': 'Shop & Co', 'taxpayer_tin': '123'}, 'receipts': receipts,
		}), content_type='application/json', HTTP_X_LORA_BRANCH_KEY=key or f'key-{branch}')

	def report(self, **query):
		return self.client.get('/api/fiscal/report/', {'from': '2026-11', 'to': '2026-11', **query}).json()

	def test_totals_match_the_app_for_one_and_all_branches(self):
		credit = self.receipt(2, type='CreditNote', total=-5, taxes=[{'code': 'A', 'percent': 15.5, 'tax': -0.67, 'sales': -5}], payments=[{'method': 'Cash', 'amount': -5}])
		flagged = self.receipt(1, currency='ZWG', total=20, taxes=[{'code': 'C', 'percent': None, 'tax': 0, 'sales': 20}], errors=[{'code': 'RCPT020', 'color': 'Red', 'description': 'Bad signature'}])
		self.assertEqual(self.upload('BranchA', 101, [self.receipt(1), credit]).json()['saved'], 2)
		self.upload('BranchB', 202, [flagged, self.receipt(3, date='2026-12-01T00:00:00')])
		data = self.report()
		usd, zwg = data['report']['currencies']
		self.assertEqual((usd['invoices'], usd['credit_notes'], float(usd['total']), float(usd['tax'])), (1, 1, 6.55, 0.88))
		self.assertEqual((zwg['flagged'], float(zwg['total'])), (1, 20))
		self.assertEqual([(row['currency'], row['code'], row['percent'], float(row['excl'])) for row in data['report']['taxes']], [('USD', 'A', '15.50', 5.67), ('ZWG', 'C', '0.00', 20)])
		self.assertEqual((usd['invalid'], zwg['invalid']), (0, 1))
		self.assertEqual(data['missing_branches'], ['BranchC'])
		self.assertEqual([row['currency'] for row in self.report(branch='BranchA')['report']['currencies']], ['USD'])
		both = self.report(to='2026-12')['report']
		self.assertEqual(len(both['months']), 3)
		self.assertEqual([(row['month'], row['currency'], float(row['tax'])) for row in both['month_taxes']], [('2026-11', 'USD', 0.88), ('2026-11', 'ZWG', 0), ('2026-12', 'USD', 1.55)])

	def test_resending_updates_instead_of_duplicating(self):
		first = self.upload('BranchA', 101, [self.receipt(1, pending=True)]).json()
		self.assertEqual(self.report()['report']['currencies'][0]['pending'], 1)
		self.assertEqual(self.upload('BranchA', 101, [self.receipt(1), self.receipt(1)]).json()['sync_token'], first['sync_token'])
		row = self.report()['report']['currencies'][0]
		self.assertEqual((row['invoices'], row['pending']), (1, 0))

	def test_receipts_without_a_device_count_once_after_a_device_change(self):
		self.upload('BranchA', 101, [self.receipt(1, device_unknown=True)])
		self.upload('BranchA', 103, [self.receipt(1, device_unknown=True), self.receipt(2)])
		self.assertEqual(self.report()['report']['currencies'][0]['invoices'], 2)

	def test_upload_needs_the_branch_key_and_its_own_device(self):
		self.assertEqual(self.upload('BranchA', 101, [], key='wrong').status_code, 403)
		self.assertEqual(self.upload('BranchA', 101, []).status_code, 200)
		self.assertEqual(self.upload('BranchB', 101, [self.receipt(1)]).status_code, 409)
		self.assertEqual(self.report()['report']['currencies'], [])

	def test_unreadable_receipts_are_counted_not_fatal(self):
		bad = [self.receipt(2, date='nope'), self.receipt(3, total='NaN'), {**self.receipt(4), 'global_no': 'x'}, 'text']
		reply = self.upload('BranchA', 101, [self.receipt(1)] + bad).json()
		self.assertEqual((reply['saved'], reply['rejected']), (1, 4))

	def test_csv_and_pdf(self):
		self.upload('BranchA', 101, [self.receipt(1, invoice_no='=1+1'), self.receipt(2, total=-5, errors=[{'code': 'X', 'color': 'Yellow', 'description': '<b> & more'}])])
		response = self.client.get('/api/fiscal/report/csv/', {'from': '2026-11'})
		text = b''.join(response.streaming_content).decode('utf-8-sig')
		self.assertIn('"\'=1+1"', text)
		self.assertIn('"-5.00"', text)
		self.assertEqual(len(text.splitlines()), 3)
		response = self.client.get('/api/fiscal/report/pdf/', {'from': '2026-11'})
		self.assertTrue(response.content.startswith(b'%PDF'))
		self.assertEqual(self.client.get('/api/fiscal/report/pdf/', {'from': '2020-01'}).status_code, 200)

	def test_invalid_flagged_and_waiting_lists(self):
		def error(color, code='RCPT020'):
			return {'code': code, 'color': color, 'description': f'{color} problem'}
		self.upload('BranchA', 101, [
			self.receipt(1), self.receipt(2, errors=[error('Yellow'), error('red', 'RCPT013')]), self.receipt(3, errors=[error('Yellow')]),
			self.receipt(4, pending=True, receipt_id=0), self.receipt(5, date='2026-10-05T10:00:00', errors=[error('Red')]),
		])
		self.upload('BranchB', 202, [self.receipt(n, date=f'2026-11-12T10:{n:02}:00', errors=[error('Red')]) for n in range(1, 56)])
		def receipts(**query):
			return self.client.get('/api/fiscal/report/receipts/', {'from': '2026-11', 'to': '2026-11', **query}).json()
		everything = receipts()
		self.assertEqual(everything['counts'], {'invalid': 56, 'flagged': 57, 'waiting': 1})
		self.assertEqual((len(everything['receipts']), everything['pages'], everything['receipts'][0]['global_no']), (50, 2, 55))
		self.assertEqual([row['branch'] for row in receipts(page=2)['receipts']], ['BranchB'] * 5 + ['BranchA'])
		self.assertEqual(receipts(page='999')['page'], 2)
		branch = receipts(branch='BranchA')
		self.assertEqual(([row['global_no'] for row in branch['receipts']], branch['invalid_other_months']), ([2], 1))
		self.assertEqual(branch['receipts'][0]['errors'][1]['code'], 'RCPT013')
		self.assertEqual([row['global_no'] for row in receipts(branch='BranchA', status='flagged')['receipts']], [3, 2])
		self.assertEqual([row['global_no'] for row in receipts(status='waiting')['receipts']], [4])
		self.assertEqual([row['branch'] for row in receipts(q='inv2', branch='BranchA')['receipts']], ['BranchA'])
		self.assertEqual(receipts(q='zzz')['receipts'], [])
		self.assertEqual(self.client.get('/api/fiscal/report/receipts/', {'status': 'other'}).status_code, 400)
		response = self.client.get('/api/fiscal/report/csv/', {'from': '2026-11', 'branch': 'BranchA', 'status': 'invalid'})
		self.assertEqual(len(b''.join(response.streaming_content).decode().splitlines()), 2)
		self.assertIn('Invalid_Fiscal_Report', response['Content-Disposition'])

	def test_reports_are_for_superusers(self):
		self.assertEqual(self.client.get('/tax-reports/').status_code, 200)
		self.client.force_login(get_user_model().objects.create_user(username='clerk3', password='ClerkPass4182!'))
		for url in ['/tax-reports/', '/api/fiscal/report/', '/api/fiscal/report/receipts/', '/api/fiscal/report/csv/', '/api/fiscal/report/pdf/']:
			self.assertEqual(self.client.get(url).status_code, 302)


class BranchMirrorTests(TestCase):
    """Branch POS tables travel to the Main PC in fingerprinted blocks."""
    EMPTY = {
        'Products': {}, 'ProductStockBalances': {}, 'Movement': {}, 'PaymentMethodsActual': {},
        'InvoiceNumbersSales': {}, 'CreditNoteNumbers': {}, 'ShiftDetail': {}, 'Branches': {},
    }

    def setUp(self):
        from loraApi.models import BranchApiKey
        from loraApi.views import hash_branch_key
        for branch in ('WEST', 'SISK', 'MAIN'):
            BranchApiKey.objects.create(branch=branch, key_hash=hash_branch_key(f'{branch}-key'), created_by='t')

    def post(self, path, body, key):
        return self.client.post(path, data=json.dumps(body), content_type='application/json', headers={'X-Lora-Branch-Key': key})

    def chunk(self, table, bucket, rows):
        import base64, gzip, hashlib
        content = json.dumps({'columns': ['EntryNo', 'Quantity'], 'rows': rows}).encode()
        return {
            'table': table, 'bucket': bucket, 'hash': hashlib.sha256(content).hexdigest(),
            'data': base64.b64encode(gzip.compress(content)).decode(),
        }

    def manifest(self, chunks, full=True, branch='WEST', key=None):
        tables = {name: {} for name in self.EMPTY} if full else {}
        for item in chunks:
            tables.setdefault(item['table'], {})[str(item['bucket'])] = item['hash']
        return self.post('/api/mirror/branch/', {'branch': branch, 'tables': tables, 'full': full}, key or f'{branch}-key')

    def upload(self, chunks, branch='WEST', key=None):
        return self.post('/api/mirror/branch/chunks/', {'branch': branch, 'chunks': chunks}, key or f'{branch}-key')

    def main(self, branch=''):
        return self.client.get(f'/api/mirror/main/?branch={branch}', headers={'X-Lora-Branch-Key': 'MAIN-key'}).json()

    def test_only_changed_blocks_travel_and_main_gets_exact_data(self):
        first, second = self.chunk('Movement', 0, [['1', '2.5']]), self.chunk('Movement', 1, [['501', None]])
        self.assertEqual(len(self.manifest([first, second]).json()['needed']), 2)
        self.assertFalse(self.main()['branches'][0]['complete'])
        self.assertEqual(self.upload([first, second]).json()['saved'], 2)
        self.assertEqual(self.manifest([first, second]).json()['needed'], [])
        self.assertTrue(self.main()['branches'][0]['complete'])
        version = self.main()['branches'][0]['version']

        changed = self.chunk('Movement', 1, [['501', '9']])
        self.assertEqual(self.manifest([changed], full=False).json()['needed'], [{'table': 'Movement', 'bucket': 1}])
        self.upload([changed])
        self.assertGreater(self.main()['branches'][0]['version'], version)
        self.assertEqual({item['hash'] for item in self.main('west')['chunks']}, {first['hash'], changed['hash']})
        got = self.post('/api/mirror/main/chunks/', {'branch': 'WEST', 'chunks': [{'table': 'Movement', 'bucket': 1}]}, 'MAIN-key').json()['chunks']
        self.assertEqual([(item['hash'], item['data']) for item in got], [(changed['hash'], changed['data'])])

        # A block the branch no longer has goes away with the next full list, not with a partial one.
        self.manifest([first], full=False)
        self.assertEqual(len(self.main('WEST')['chunks']), 2)
        self.manifest([first])
        self.assertEqual(len(self.main('WEST')['chunks']), 1)

    def test_keys_are_needed(self):
        item = self.chunk('Movement', 0, [['1', '2']])
        self.assertEqual(self.manifest([item], key='SISK-key').status_code, 403)
        self.assertEqual(self.upload([item], key='MAIN-key').status_code, 403)
        self.upload([item])
        for key in ('', 'WEST-key'):
            self.assertEqual(self.client.get('/api/mirror/main/', headers={'X-Lora-Branch-Key': key}).status_code, 403)
            self.assertEqual(self.post('/api/mirror/main/chunks/', {'branch': 'WEST', 'chunks': []}, key).status_code, 403)

    def test_damaged_blocks_are_refused(self):
        item = self.chunk('Movement', 0, [['1', '2']])
        for broken in ({**item, 'hash': '0' * 64}, {**item, 'data': item['data'][:-8]}, {**item, 'table': 'Users'}, {'table': 'Movement'}):
            self.assertEqual(self.upload([broken]).status_code, 400)
        uneven = self.chunk('Movement', 0, [['1']])
        self.assertEqual(self.upload([uneven]).status_code, 400)
        self.assertEqual(self.main()['branches'], [])

    def test_wrong_database_cannot_wipe_the_history(self):
        chunks = [self.chunk('Movement', number, [[str(number), '1']]) for number in range(12)]
        self.manifest(chunks)
        self.upload(chunks)
        self.assertEqual(self.manifest(chunks[:3]).status_code, 409)
        self.assertEqual(len(self.main('WEST')['chunks']), 12)
        self.assertEqual(self.manifest(chunks[:10]).status_code, 200)
        self.assertEqual(len(self.main('WEST')['chunks']), 10)

    def test_main_is_told_which_branches_keep_their_own_products(self):
        BranchVisibility.objects.create(branch='SISK', share_products=False)
        for branch in ('WEST', 'SISK'):
            self.manifest([], branch=branch)
        self.assertEqual({item['branch']: item['own_products'] for item in self.main()['branches']}, {'WEST': False, 'SISK': True})

