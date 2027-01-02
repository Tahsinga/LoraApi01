from django.db import models
from django.db.models.functions import Upper


class DeletionRecord(models.Model):
	deletion_id = models.CharField(max_length=255, primary_key=True)
	branch = models.CharField(max_length=255, blank=True, default='')
	invoice = models.CharField(max_length=255)
	product_id = models.CharField(max_length=255, blank=True, null=True)
	entry_no = models.CharField(max_length=255, blank=True, default='')
	action = models.CharField(max_length=100, default='delete')
	status = models.CharField(max_length=20, default='pending')
	timestamp = models.DateTimeField(auto_now_add=True)
	source = models.CharField(max_length=100, default='unknown')
	deleted_from_main = models.BooleanField(default=False)
	message = models.TextField(blank=True, default='')
	receipt_products = models.TextField(blank=True, default='[]')
	receipt_total = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
	deleted_rows = models.IntegerField(null=True, blank=True)
	deleted_by = models.CharField(max_length=255, blank=True, default='')
	confirmed_branch = models.CharField(max_length=255, blank=True, null=True)
	confirmation_timestamp = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ['timestamp']
		indexes = [
			models.Index(fields=['status', 'timestamp']),
			models.Index(fields=['status', 'confirmation_timestamp']),
		]


class SalesReportRequest(models.Model):
	request_id = models.CharField(max_length=255, primary_key=True)
	branch = models.CharField(max_length=255)
	report_date = models.DateField()
	scheduled_at = models.DateTimeField(null=True, blank=True)
	status = models.CharField(max_length=20, default='pending')
	requested_by = models.CharField(max_length=255, blank=True, default='')
	requested_at = models.DateTimeField(auto_now_add=True)
	completed_at = models.DateTimeField(null=True, blank=True)
	row_count = models.IntegerField(null=True, blank=True)
	error_message = models.TextField(blank=True, default='')

	class Meta:
		ordering = ['-requested_at']


class SalesReportSchedule(models.Model):
	branch = models.CharField(max_length=255, unique=True)
	report_time = models.TimeField()
	timezone = models.CharField(max_length=64, default='UTC')
	last_queued_date = models.DateField(null=True, blank=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['branch']


class InvoiceReprintRequest(models.Model):
	request_id = models.CharField(max_length=255, primary_key=True)
	branch = models.CharField(max_length=255)
	invoice = models.CharField(max_length=255)
	status = models.CharField(max_length=20, default='pending')
	requested_by = models.CharField(max_length=255, blank=True, default='')
	requested_at = models.DateTimeField(auto_now_add=True)
	completed_at = models.DateTimeField(null=True, blank=True)
	error_message = models.TextField(blank=True, default='')

	class Meta:
		ordering = ['requested_at']


class MainStockBalance(models.Model):
	product_id = models.IntegerField(unique=True)
	product_name = models.CharField(max_length=255, blank=True, default='')
	quantity = models.DecimalField(max_digits=18, decimal_places=0, default=0)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['product_id']


class StockTransfer(models.Model):
	transfer_id = models.CharField(max_length=255, primary_key=True)
	branch = models.CharField(max_length=255)
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=255, blank=True, default='')
	quantity = models.DecimalField(max_digits=18, decimal_places=0)
	target_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	status = models.CharField(max_length=20, default='pending')
	created_by = models.CharField(max_length=255, blank=True, default='')
	created_at = models.DateTimeField(auto_now_add=True)
	claimed_at = models.DateTimeField(null=True, blank=True)
	retry_count = models.PositiveIntegerField(default=0)
	retry_after = models.DateTimeField(null=True, blank=True)
	completed_at = models.DateTimeField(null=True, blank=True)
	branch_stock_applied = models.BooleanField(default=False)
	# Movement adjustment report: the balances when the adjustment was queued, and the
	# balances the branch read back from Quantum after applying it (POSViewer 1.47+).
	before_branch_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	before_movement_balance = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	after_branch_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	after_movement_balance = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	# Set on a fix command: the earlier adjustment whose undone sales this one takes back off.
	# Only POSViewer 1.49+ (which asks with live=1) receives these.
	repair_of = models.CharField(max_length=255, blank=True, default='')
	# Why the branch could not apply it the last time it tried (cleared once it succeeds).
	last_error = models.CharField(max_length=500, blank=True, default='')
	# Correction worked out on the website: units to take off (negative: put back).
	repair_amount = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	# Why the stock take was done, typed by the user; copied to the movement row.
	reference = models.CharField(max_length=255, blank=True, default='')

	class Meta:
		ordering = ['created_at']
		indexes = [
			models.Index(fields=['branch', 'created_at']),
			models.Index(fields=['branch', 'product_id', 'created_at']),
		]


class StockMovement(models.Model):
	MOVEMENT_TYPES = [
		('received', 'New stock'),
		('sold', 'Sold'),
		('stocktake', 'Stocktake'),
		('maintained', 'Maintained'),
		('adjusted', 'Stock adjusted'),
	]
	branch = models.CharField(max_length=255, blank=True, default='')
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=255, blank=True, default='')
	movement_type = models.CharField(max_length=20, choices=MOVEMENT_TYPES)
	quantity = models.DecimalField(max_digits=18, decimal_places=0)
	created_at = models.DateTimeField(auto_now_add=True)
	source = models.CharField(max_length=100, blank=True, default='')
	# Why the stock take was done (from the StockTransfer that created this row).
	reference = models.CharField(max_length=255, blank=True, default='')

	class Meta:
		ordering = ['created_at']
		indexes = [
			models.Index(fields=['created_at']),
			models.Index(fields=['branch', 'created_at']),
			models.Index(Upper('branch'), 'product_id', 'movement_type', models.F('created_at').desc(), name='sm_upper_branch_prod_type_idx'),
			models.Index(
				Upper('branch'), 'product_id', models.F('created_at').desc(), models.F('id').desc(),
				name='sm_latest_adjustment_idx',
				condition=models.Q(movement_type__in=['adjusted', 'stocktake', 'maintained']),
			),
		]


class ProductCatalog(models.Model):
	branch = models.CharField(max_length=255, default='')
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=250, blank=True, default='')
	product_code = models.CharField(max_length=50, blank=True, default='')
	barcode = models.CharField(max_length=100, blank=True, default='')
	available_quantity = models.DecimalField(max_digits=18, decimal_places=0, default=0)
	selling_price = models.DecimalField(max_digits=18, decimal_places=2, default=0)
	sold_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	pos_movement_date = models.DateField(null=True, blank=True)
	pos_sold_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	pos_received_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	# The balance Quantum's Product Movement screen shows (all stock-in minus stock-out at the
	# branch). Reported by POSViewer 1.46+; null means the branch has not reported it yet.
	pos_movement_balance = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	branch_confirmed = models.BooleanField(default=True)
	pending_price_update = models.BooleanField(default=False)
	pending_selling_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
	tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
	# Cost price (Quantum Products.Cost); empty until the branch POS reports it.
	cost_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
	# Cost set on the website that the branch POS has not reported back yet; while it
	# is set, a POS snapshot with the old cost must not overwrite the web edit.
	pending_cost_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
	# The cost before the waiting web cost was saved, put back if the update is cancelled.
	previous_cost_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
	# Name set on the website that the branch POS has not reported back yet; while it is
	# set, a POS snapshot with the old name must not overwrite the web edit.
	pending_product_name = models.CharField(max_length=250, blank=True, default='')
	pending_product_creation = models.BooleanField(default=False)
	pending_stock_adjustment = models.BooleanField(default=False)
	pending_stock_quantity = models.DecimalField(max_digits=18, decimal_places=0, null=True, blank=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['product_name', 'product_id']
		indexes = [
			models.Index(fields=['branch', 'branch_confirmed']),
			models.Index(fields=['branch', 'product_name']),
			models.Index(Upper('branch'), 'product_id', name='pc_upper_branch_product_idx'),
			models.Index(fields=['updated_at'], name='pc_updated_at_idx'),
		]
		constraints = [
			models.UniqueConstraint(fields=['branch', 'product_id'], name='unique_branch_product'),
		]


class ProductIdCounter(models.Model):
	"""The last Product ID used for a product added on the website (one row, pk=1)."""
	last_product_id = models.IntegerField(default=12_099_999)
	updated_by = models.CharField(max_length=255, blank=True, default='')
	updated_at = models.DateTimeField(auto_now=True)


class ProductDeletionRequest(models.Model):
	STATUS_CHOICES = [('pending', 'Pending'), ('completed', 'Completed'), ('failed', 'Failed'), ('restored', 'Restored')]
	branch = models.CharField(max_length=255)
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=250, blank=True, default='')
	product_code = models.CharField(max_length=50, blank=True, default='')
	barcode = models.CharField(max_length=100, blank=True, default='')
	selling_price = models.DecimalField(max_digits=18, decimal_places=2, default=0)
	tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
	requested_by = models.CharField(max_length=255, blank=True, default='')
	status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
	error = models.TextField(blank=True, default='')
	# On: deleted at this branch only (it keeps its own products, with its own numbering).
	branch_only = models.BooleanField(default=False)
	requested_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['requested_at']
		indexes = [
			models.Index(fields=['branch', 'status', 'updated_at'], name='proddelete_branch_status_idx'),
			models.Index(fields=['product_id'], name='proddelete_product_idx'),
		]


class DeletedProductSighting(models.Model):
	"""A product deleted on the website that a branch POS still reports as active.

	Recorded from branch stock snapshots so the website can show where a deleted
	product is still on sale; cleared when that branch deletes it or it is restored.
	"""
	# Matches migration 0038, which created this id as a regular AutoField.
	id = models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')
	branch = models.CharField(max_length=255)
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=250, blank=True, default='')
	available_quantity = models.DecimalField(max_digits=18, decimal_places=0, default=0)
	last_seen = models.DateTimeField()

	class Meta:
		ordering = ['product_id', 'branch']
		constraints = [
			models.UniqueConstraint(fields=['branch', 'product_id'], name='unique_deleted_product_sighting'),
		]
		indexes = [
			models.Index(fields=['product_id'], name='deleted_sighting_product_idx'),
		]


class ProductRename(models.Model):
	"""A product name changed on the website, kept so the site can show where it arrived."""
	id = models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')
	product_id = models.IntegerField()
	old_name = models.CharField(max_length=250, blank=True, default='')
	new_name = models.CharField(max_length=250)
	renamed_by = models.CharField(max_length=255, blank=True, default='')
	renamed_at = models.DateTimeField()

	class Meta:
		ordering = ['-renamed_at', '-id']
		indexes = [
			models.Index(fields=['product_id', '-renamed_at'], name='product_rename_product_idx'),
			models.Index(fields=['-renamed_at'], name='product_rename_time_idx'),
		]


class ProductRenameBranch(models.Model):
	"""One branch of a rename; confirmed_at is set when that branch's own POS reports the new name."""
	id = models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')
	rename = models.ForeignKey(ProductRename, on_delete=models.CASCADE, related_name='branches')
	branch = models.CharField(max_length=255)
	confirmed_at = models.DateTimeField(null=True, blank=True)
	# Who last pressed Force update to send the name to this branch again.
	forced_by = models.CharField(max_length=255, blank=True, default='')

	class Meta:
		ordering = ['branch']
		constraints = [
			models.UniqueConstraint(fields=['rename', 'branch'], name='unique_product_rename_branch'),
		]
		indexes = [
			models.Index(fields=['branch', 'confirmed_at'], name='product_rename_branch_idx'),
		]


class RenameIgnoredBranch(models.Model):
	"""A branch left out of rename tracking (old or test branches); it can be added back."""
	id = models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')
	branch = models.CharField(max_length=255, unique=True)
	removed_by = models.CharField(max_length=255, blank=True, default='')
	removed_at = models.DateTimeField()

	class Meta:
		ordering = ['branch']


class BranchHeartbeat(models.Model):
	branch = models.CharField(max_length=255, unique=True)
	device_role = models.CharField(max_length=50, default='Branch PC')
	last_seen = models.DateTimeField()

	class Meta:
		ordering = ['branch']
		indexes = [
			models.Index(fields=['last_seen']),
		]


class BranchVisibility(models.Model):
	"""Per-branch display settings. Branches without a row are shown by default."""
	branch = models.CharField(max_length=255, unique=True)
	show_in_main_stock = models.BooleanField(default=True)
	# Off: this branch's products are not sent to other branches, and it receives none.
	share_products = models.BooleanField(default=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['branch']


class BranchProductRemoval(models.Model):
	"""Deactivate one product at one branch only (unlike ProductDeletionRequest, which is global).

	Used to take back products that were shared out from a branch that no longer shares.
	Delivered to the branch PC inside pending_product_deletions with a negative request_id.
	"""
	STATUS_CHOICES = [('pending', 'Pending'), ('completed', 'Completed'), ('failed', 'Failed')]
	branch = models.CharField(max_length=255)
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=250, blank=True, default='')
	source_branch = models.CharField(max_length=255)
	status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
	error = models.TextField(blank=True, default='')
	requested_by = models.CharField(max_length=255, blank=True, default='')
	requested_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['requested_at', 'id']
		indexes = [
			models.Index(fields=['branch', 'status'], name='prodremoval_branch_status_idx'),
			models.Index(fields=['source_branch', 'status'], name='prodremoval_source_idx'),
		]
		constraints = [
			models.UniqueConstraint(fields=['branch', 'product_id'], name='uniq_branch_product_removal'),
		]


class ProductCaseLink(models.Model):
	"""A parent (case) to child (unit) product link set in Lora and pushed to every branch.

	Mirrors Quantum's Products columns: the child gets caseparentproductid=parent, and the
	parent gets iscase=1 with caseqty=case_qty (units of the child in one parent case).
	Removed links are kept with removed=True so branches can clear them on their next sync.
	"""
	child_product_id = models.IntegerField(unique=True)
	child_name = models.CharField(max_length=250, blank=True, default='')
	parent_product_id = models.IntegerField()
	parent_name = models.CharField(max_length=250, blank=True, default='')
	case_qty = models.PositiveIntegerField(default=0)
	removed = models.BooleanField(default=False)
	updated_by = models.CharField(max_length=255, blank=True, default='')
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['parent_name', 'child_name']
		indexes = [
			models.Index(fields=['updated_at'], name='caselink_updated_idx'),
			models.Index(fields=['parent_product_id'], name='caselink_parent_idx'),
		]


class BranchCaseSetting(models.Model):
	"""What a branch's Quantum Products table currently has for case/parent/child settings."""
	branch = models.CharField(max_length=255)
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=250, blank=True, default='')
	is_case = models.IntegerField(default=0)
	case_qty = models.IntegerField(default=0)
	parent_product_id = models.IntegerField(default=0)
	reported_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ['branch', 'product_id']
		constraints = [
			models.UniqueConstraint(fields=['branch', 'product_id'], name='unique_branch_case_setting'),
		]


class BranchCaseReport(models.Model):
	"""When a branch last reported its case settings (even if it has none)."""
	branch = models.CharField(max_length=255, unique=True)
	reported_at = models.DateTimeField(auto_now=True)


class PosUserCommand(models.Model):
	"""A change to a Quantum POS user or shift, queued for one branch's POS to apply.

	A password travels only inside a pending command and is wiped once the branch
	reports back (or the command expires); Lora does not keep POS passwords.
	"""
	ACTIONS = [
		('save_user', 'Create or update user'),
		('deactivate_user', 'Block user'),
		('delete_user', 'Delete user'),
		('set_password', 'Change password'),
		('close_shift', 'Close shift'),
		('open_shift', 'Open shift'),
	]
	command_id = models.CharField(max_length=64, primary_key=True)
	branch = models.CharField(max_length=255)
	action = models.CharField(max_length=30, choices=ACTIONS)
	username = models.CharField(max_length=100)
	payload = models.TextField(blank=True, default='{}')
	status = models.CharField(max_length=20, default='pending')
	error = models.TextField(blank=True, default='')
	created_by = models.CharField(max_length=255, blank=True, default='')
	created_at = models.DateTimeField(auto_now_add=True)
	completed_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ['created_at']
		indexes = [
			models.Index(fields=['branch', 'status', 'created_at'], name='posusercmd_branch_status_idx'),
		]


class BranchPosUser(models.Model):
	"""A user as the branch's Quantum Users table reports it (never the password)."""
	branch = models.CharField(max_length=255)
	username = models.CharField(max_length=100)
	real_name = models.CharField(max_length=255, blank=True, default='')
	is_active = models.BooleanField(default=True)
	is_admin = models.BooleanField(default=False)
	is_supervisor = models.BooleanField(default=False)
	user_branch = models.CharField(max_length=255, blank=True, default='')
	is_all_branches = models.BooleanField(default=False)

	class Meta:
		ordering = ['branch', 'username']
		constraints = [
			models.UniqueConstraint(fields=['branch', 'username'], name='unique_branch_pos_user'),
		]


class BranchShift(models.Model):
	"""A recent shift from the branch's Quantum ShiftDetail table."""
	branch = models.CharField(max_length=255)
	username = models.CharField(max_length=100)
	shift_name = models.CharField(max_length=100, blank=True, default='')
	shift_date = models.IntegerField()
	start_time = models.IntegerField(default=0)
	end_time = models.IntegerField(default=0)
	is_closed = models.BooleanField(default=False)

	class Meta:
		ordering = ['-shift_date', '-start_time']
		indexes = [
			models.Index(fields=['branch', 'shift_date'], name='branchshift_branch_date_idx'),
		]


class BranchPosReport(models.Model):
	"""When a branch last reported its POS users and shifts."""
	branch = models.CharField(max_length=255, unique=True)
	reported_at = models.DateTimeField(auto_now=True)


class BranchApiKey(models.Model):
	"""Secret a branch's POSViewer must send to collect POS user changes. Only a SHA-256 hash is stored."""
	branch = models.CharField(max_length=255, unique=True)
	key_hash = models.CharField(max_length=64)
	created_by = models.CharField(max_length=255, blank=True, default='')
	created_at = models.DateTimeField(auto_now=True)


class BranchSalesDay(models.Model):
	"""One branch's end-of-day sales report figures for one day, as its POS worked them out.

	The branch sends the whole day each time it changes, so the row is replaced, not added to.
	Kept for good, so the report can be shown or printed again for any day.
	"""
	branch = models.CharField(max_length=255)
	sale_date = models.DateField()
	receipts = models.PositiveIntegerField(default=0)
	total_usd = models.DecimalField(max_digits=24, decimal_places=6, default=0)
	# [{cashier, receipts, returns_usd, methods: [{method, currency, paid, usd, tax_paid, tax_usd}]}]
	cashiers = models.JSONField(default=list, blank=True)
	# [{invoice, part, cashier, paid, currency}]
	cancelled = models.JSONField(default=list, blank=True)
	updated_at = models.DateTimeField()

	class Meta:
		ordering = ['-sale_date', 'branch']
		constraints = [
			models.UniqueConstraint(fields=['sale_date', 'branch'], name='uniq_branch_sales_day'),
		]


class BranchSaleLine(models.Model):
	"""One product line of one receipt, as the branch POS sold it. Replaced day by day like BranchSalesDay."""
	branch = models.CharField(max_length=255)
	sale_date = models.DateField()
	invoice = models.CharField(max_length=100)
	cashier = models.CharField(max_length=150, blank=True, default='')
	sale_time = models.CharField(max_length=20, blank=True, default='')
	product_id = models.IntegerField()
	product_name = models.CharField(max_length=255, blank=True, default='')
	quantity = models.DecimalField(max_digits=18, decimal_places=3, default=0)
	total_usd = models.DecimalField(max_digits=24, decimal_places=6, default=0)
	returned = models.BooleanField(default=False)

	class Meta:
		ordering = ['-sale_date', 'branch', 'invoice', 'id']
		indexes = [
			models.Index(fields=['branch', 'sale_date'], name='sale_line_branch_day_idx'),
			models.Index(fields=['branch', 'product_id'], name='sale_line_branch_prod_idx'),
		]


class SalesReportPrint(models.Model):
	"""A sales report run on the website and sent to one branch's receipt printer."""
	STATUS_CHOICES = [('pending', 'Pending'), ('sent', 'Sent to printer'), ('printed', 'Printed'), ('failed', 'Failed'), ('cancelled', 'Cancelled')]

	job_id = models.CharField(max_length=64, primary_key=True)
	print_branch = models.CharField(max_length=255)
	report_branch = models.CharField(max_length=255)
	report_date = models.DateField()
	cashier = models.CharField(max_length=150, blank=True, default='')
	title = models.CharField(max_length=255, blank=True, default='')
	lines = models.JSONField(default=list, blank=True)
	status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
	error = models.TextField(blank=True, default='')
	requested_by = models.CharField(max_length=255, blank=True, default='')
	requested_at = models.DateTimeField(auto_now_add=True)
	sent_at = models.DateTimeField(null=True, blank=True)
	completed_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ['-requested_at']


class PosViewerRelease(models.Model):
	"""An installer uploaded on the Settings page, for branches to update themselves."""
	# 'posviewer', or 'fiscal' for Lora Fiscalisation (installed at the branch by POSViewer).
	app = models.CharField(max_length=20, default='posviewer')
	version = models.CharField(max_length=30)
	size = models.BigIntegerField(default=0)
	sha256 = models.CharField(max_length=64, blank=True, default='')
	received = models.BigIntegerField(default=0)
	is_complete = models.BooleanField(default=False)
	uploaded_by = models.CharField(max_length=150, blank=True, default='')
	uploaded_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		ordering = ['-uploaded_at']
		constraints = [models.UniqueConstraint(fields=['app', 'version'], name='unique_release_per_app')]


class PosViewerBranchUpdate(models.Model):
	"""Which version of an app a branch runs, and an update asked for from the website."""
	app = models.CharField(max_length=20, default='posviewer')
	branch = models.CharField(max_length=255)
	app_version = models.CharField(max_length=30, blank=True, default='')
	checked_at = models.DateTimeField(null=True, blank=True)
	update_to = models.CharField(max_length=30, blank=True, default='')
	requested_by = models.CharField(max_length=150, blank=True, default='')
	requested_at = models.DateTimeField(null=True, blank=True)
	status = models.CharField(max_length=20, blank=True, default='')
	progress = models.PositiveSmallIntegerField(default=0)
	message = models.CharField(max_length=500, blank=True, default='')
	status_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ['branch']
		constraints = [models.UniqueConstraint(fields=['app', 'branch'], name='unique_branch_update_per_app')]


class FiscalDevice(models.Model):
	"""A ZIMRA fiscal device and the branch it belongs to. A device counts under one branch only."""
	device_id = models.BigIntegerField(unique=True)
	branch = models.CharField(max_length=255)
	# The branch resends its full receipt history whenever it has not seen this token.
	sync_token = models.CharField(max_length=32)
	taxpayer_name = models.CharField(max_length=255, blank=True, default='')
	taxpayer_tin = models.CharField(max_length=50, blank=True, default='')
	vat_number = models.CharField(max_length=50, blank=True, default='')
	serial_no = models.CharField(max_length=100, blank=True, default='')
	device_branch_name = models.CharField(max_length=255, blank=True, default='')
	last_upload_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ['branch', 'device_id']

	def __str__(self):
		return f'{self.device_id} ({self.branch})'


class FiscalReceipt(models.Model):
	"""A receipt recorded by a branch's LoraPOS fiscalisation app."""
	device = models.ForeignKey(FiscalDevice, on_delete=models.CASCADE, related_name='receipts')
	# Old app versions did not save the device number on each receipt.
	device_unknown = models.BooleanField(default=False)
	global_no = models.BigIntegerField()
	# The branch's own clock time, stored unconverted (labelled UTC).
	receipt_date = models.DateTimeField()
	invoice_no = models.CharField(max_length=100, blank=True, default='')
	fiscal_day_no = models.IntegerField(null=True, blank=True)
	receipt_id = models.BigIntegerField(default=0)
	receipt_type = models.CharField(max_length=30, default='FiscalInvoice')
	currency = models.CharField(max_length=10, default='USD')
	total = models.DecimalField(max_digits=20, decimal_places=4, default=0)
	taxes = models.JSONField(default=list)
	payments = models.JSONField(default=list)
	errors = models.JSONField(default=list)
	# Signed by the branch but not yet accepted by ZIMRA.
	pending = models.BooleanField(default=False)

	class Meta:
		ordering = ['receipt_date', 'global_no']
		constraints = [
			models.UniqueConstraint(fields=['device', 'global_no', 'receipt_date'], name='unique_fiscal_receipt'),
		]
		indexes = [
			models.Index(fields=['receipt_date'], name='fiscalreceipt_date_idx'),
		]


class BranchMirror(models.Model):
	"""One branch's exact copy of its POS tables, on its way to the Main PC (see branch_mirror.py)."""
	branch = models.CharField(max_length=255, unique=True)
	# Goes up with every change, so the Main PC only looks at branches that changed.
	version = models.BigIntegerField(default=0)
	complete = models.BooleanField(default=False)
	last_full_at = models.DateTimeField(null=True, blank=True)
	last_seen_at = models.DateTimeField(null=True, blank=True)

	def __str__(self):
		return self.branch


class BranchMirrorChunk(models.Model):
	"""A block of rows from one POS table, gzipped JSON, with the SHA-256 of its contents."""
	mirror = models.ForeignKey(BranchMirror, on_delete=models.CASCADE, related_name='chunks')
	table_name = models.CharField(max_length=60)
	bucket = models.IntegerField()
	content_hash = models.CharField(max_length=64)
	row_count = models.PositiveIntegerField(default=0)
	data = models.BinaryField()
	updated_at = models.DateTimeField()

	class Meta:
		constraints = [
			models.UniqueConstraint(fields=['mirror', 'table_name', 'bucket'], name='unique_branch_mirror_chunk'),
		]
