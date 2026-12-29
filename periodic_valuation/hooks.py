app_name = "periodic_valuation"
app_title = "Periodic Valuation"
app_publisher = "Quark Cyber Systems"
app_description = "Periodic Moving Average and Standard Cost valuation kernels for ERPNext"
app_email = "vivek@quarkcs.com"
app_license = "gpl-3.0"

required_apps = ["erpnext", "qcs_platform"]

# What this app governs, answered through the platform's contracts
# (Build 0.1 §8): its ledger adapter, its event-log rows, its per-company
# settings and the Inventory Period as a posting calendar.
qcs_platform_registration = "periodic_valuation.platform.get_registration"

# Valuation-method -> posting-kernel registry, consulted by qcs_platform's
# routing (core patch P1, core.valuation_sockets) before SLE creation.
valuation_kernels = {
	"Periodic Moving Average": "periodic_valuation.periodic_moving_average.kernel.post_via_pma_kernel",
	"Periodic Standard Cost": "periodic_valuation.periodic_standard_cost.kernel.post_via_std_kernel",
}

# Incoming-rate resolver for kernel-valued items (consulted by qcs_platform's
# get_incoming_rate socket, core patch P2, instead of SLE-based resolution).
valuation_incoming_rate = "periodic_valuation.shared.routing.get_incoming_rate"

# Landed Cost Voucher handler: stock-ratio split events instead of in-place
# SLE revaluation (consulted by qcs_platform's Landed Cost Voucher override).
valuation_landed_cost = "periodic_valuation.periodic_moving_average.landed_cost.handle_landed_cost"

# Period-aware balance resolver (qty + period MAP) for forms that show the
# current state of a routed item - Stock Reconciliation (qcs_platform's
# override and get_stock_balance_for socket, P2b), Stock Count.
valuation_current_state = "periodic_valuation.periodic_moving_average.api.get_current_state"

after_migrate = ["periodic_valuation.setup.custom_fields.after_migrate"]
after_install = ["periodic_valuation.setup.custom_fields.after_install"]

# The form behaviour for routed documents (hide core Cancel, offer Create
# Cancellation, lock a reversal, view buttons) is rendered by qcs_platform's
# form_kit from this app's registered adapter (platform.py); no JS here.

# boundary revaluations for advance-released cost versions (M11/DR-12)
scheduler_events = {
	"daily": [
		"periodic_valuation.periodic_standard_cost.doctype.item_standard_cost_version.item_standard_cost_version.materialize_pending_revaluations",
		# open the new calendar month where the two-open-months rule allows (DR-37);
		# postings roll on demand as well, this just spares the first user of the month
		"periodic_valuation.shared.period_close.roll_periods_due",
	],
}

# Refusals (direct cancel of a routed document, delete of a posted event
# row, the interim mixed-voucher rule) are answered by this app's
# LedgerAdapter through qcs_platform's dispatcher - see platform.py. Only
# effect hooks stay here.
# GA-0009-01 GAP-054: a non-monetary advance's basis correction on stock this app values (platform socket)
basis_correction_owners = ["periodic_valuation.basis_correction.basis_correction"]

doc_events = {
	"Stock Entry": {
		"validate": [
			# a reversal shows the ORIGINAL rate, not the valuation at reversal time
			# (WA-0003-01 item 5)
			"periodic_valuation.overrides.reversal_rate.restore_original_rates",
			# a cancellation is never dated before the original (STD-014)
			"periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date",
			# ...and takes back at most what is left of each row (W11 F3)
			"periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_quantities",
			# refuse at Save what the kernel refuses at Submit (STD-016)
			"periodic_valuation.overrides.posting_guard.validate_posting_open",
		],
		# ...and is its original taken back as it was posted, read after every
		# app's validate (on all six quantity doctypes below)
		"before_save": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror",
		"before_submit": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror",
	},
	"Purchase Receipt": {"validate": ["periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date", "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_quantities", "periodic_valuation.overrides.posting_guard.validate_posting_open"], "before_save": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror", "before_submit": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror"},
	"Delivery Note": {"validate": ["periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date", "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_quantities", "periodic_valuation.overrides.posting_guard.validate_posting_open"], "before_save": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror", "before_submit": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror"},
	"Sales Invoice": {"validate": ["periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date", "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_quantities", "periodic_valuation.overrides.posting_guard.validate_posting_open"], "before_save": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror", "before_submit": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror"},
	"Subcontracting Receipt": {"validate": ["periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date", "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_quantities", "periodic_valuation.overrides.posting_guard.validate_posting_open"], "before_save": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror", "before_submit": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror"},
	# a voucher's Cancellation is its original's exact copy (it mirrors the original's events)
	"Landed Cost Voucher": {"validate": ["periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date", "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_copy", "periodic_valuation.overrides.posting_guard.validate_posting_open"]},
	"Purchase Invoice": {
		"validate": ["periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_date", "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_quantities", "periodic_valuation.overrides.posting_guard.validate_posting_open"],
		"before_save": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror",
		"before_submit": "periodic_valuation.periodic_moving_average.cancellation.validate_cancellation_mirror",
		"on_submit": "periodic_valuation.periodic_moving_average.invoice_diff.on_purchase_invoice_submit",
		# the draft Accounting Ledger preview shows the final GL, ours included
		"before_gl_preview": "periodic_valuation.periodic_moving_average.invoice_diff.preview_invoice_diff",
	},
	"Stock Reconciliation": {"validate": "periodic_valuation.overrides.posting_guard.validate_posting_open"},
	# defaults-as-templates: blank STD items get the group default stamped on save
	"Item": {
		"validate": [
			# the fork's Item delta (D-029 §7 step 4) - the lock judges what the user
			# changed, before the stamp fills a blank view from the group default
			"periodic_valuation.overrides.cancel_guard.validate_periodic_item",
			"periodic_valuation.overrides.cancel_guard.stamp_settlement_view",
			# the inventory account is fixed while the item holds stock (DR-69)
			"periodic_valuation.overrides.account_guard.guard_inventory_account",
		]
	},
	"Item Group": {"validate": "periodic_valuation.overrides.account_guard.guard_inventory_account"},
	"Brand": {"validate": "periodic_valuation.overrides.account_guard.guard_inventory_account"},
	"Company": {"validate": "periodic_valuation.overrides.account_guard.guard_inventory_account"},
	# No-manual-drift rule: JEs cannot hit kernel-maintained inventory accounts
	"Journal Entry": {
		"validate": "periodic_valuation.overrides.journal_guard.block_manual_stock_journal",
	},
}

# D-118 (1): the same rule on every accounting-event posting (an Asset Value
# Adjustment or a scrap posts by events, not by a journal) - qcs_platform.posting
posting_guards = ["periodic_valuation.overrides.journal_guard.posting_guard"]

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "periodic_valuation",
# 		"logo": "/assets/periodic_valuation/logo.png",
# 		"title": "Periodic Valuation",
# 		"route": "/periodic_valuation",
# 		"has_permission": "periodic_valuation.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/periodic_valuation/css/periodic_valuation.css"
# app_include_js = "/assets/periodic_valuation/js/periodic_valuation.js"

# include js, css files in header of web template
# web_include_css = "/assets/periodic_valuation/css/periodic_valuation.css"
# web_include_js = "/assets/periodic_valuation/js/periodic_valuation.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "periodic_valuation/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "periodic_valuation/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "periodic_valuation.utils.jinja_methods",
# 	"filters": "periodic_valuation.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "periodic_valuation.install.before_install"
# after_install = "periodic_valuation.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "periodic_valuation.uninstall.before_uninstall"
# after_uninstall = "periodic_valuation.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "periodic_valuation.utils.before_app_install"
# after_app_install = "periodic_valuation.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "periodic_valuation.utils.before_app_uninstall"
# after_app_uninstall = "periodic_valuation.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "periodic_valuation.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "periodic_valuation.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"periodic_valuation.tasks.all"
# 	],
# 	"daily": [
# 		"periodic_valuation.tasks.daily"
# 	],
# 	"hourly": [
# 		"periodic_valuation.tasks.hourly"
# 	],
# 	"weekly": [
# 		"periodic_valuation.tasks.weekly"
# 	],
# 	"monthly": [
# 		"periodic_valuation.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "periodic_valuation.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "periodic_valuation.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "periodic_valuation.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {
	"Item": "periodic_valuation.dashboards.item",
	"Purchase Receipt": "periodic_valuation.dashboards.source_document",
	"Delivery Note": "periodic_valuation.dashboards.source_document",
	"Stock Entry": "periodic_valuation.dashboards.source_document",
	"Landed Cost Voucher": "periodic_valuation.dashboards.source_document",
	"Stock Reconciliation": "periodic_valuation.dashboards.source_document",
	"Purchase Invoice": "periodic_valuation.dashboards.source_document",
	"Sales Invoice": "periodic_valuation.dashboards.source_document",
}
# override_doctype_dashboards = {
# 	"Task": "periodic_valuation.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["periodic_valuation.utils.before_request"]
# after_request = ["periodic_valuation.utils.after_request"]

# Job Events
# ----------
# before_job = ["periodic_valuation.utils.before_job"]
# after_job = ["periodic_valuation.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"periodic_valuation.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

