from unittest.mock import patch

import frappe
from alaiy_os_commerce import stock_sync
from alaiy_os_commerce.patches.v0 import nayaglobal_price_lists
from alaiy_os_commerce.supplier_item import get_bulk_warehouse
from alaiy_os_commerce.tests.listing_helpers import make_customer, make_item, make_store_listing
from alaiy_os_commerce.tests.utils import pin_exchange_rate
from frappe.tests import IntegrationTestCase

from sales_engine.listing import stock
from sales_engine.sourcing import price
from sales_engine.tests.sourcing_fixtures import CUSTOMER, SUPPLIER, new_run, no_commit, set_single, set_up_store
from sales_engine.tests.test_sourcing_price import ball, demand_checked

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
OTHER = "_Test Stock Retailer"
YELLOW = "_TEST-STOCK-YELLOW"
OWN = "_TEST-STOCK-OWN"


class TestListingStock(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"stock_buffer": 2, "max_listed_qty": 30})
		set_single("Sales Engine Settings", {"live_writes": 1})
		self.conf = patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": 1})
		self.conf.start()
		self.update = patch(f"{LISTINGS}.update_listing", side_effect=self.amazon_takes)
		self.sent = self.update.start()
		make_item(YELLOW, supplier_product_id="_TEST-STOCK-1", supplier_items=[{"supplier": SUPPLIER, "supplier_part_no": "_TEST-STOCK-1"}])
		self.set_stock(12)
		self.first = make_store_listing(CUSTOMER, YELLOW, sku=f"{YELLOW}-A")
		make_customer(OTHER)
		self.second = make_store_listing(OTHER, YELLOW, sku=f"{YELLOW}-B")

	def tearDown(self):
		self.update.stop()
		self.conf.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def amazon_takes(self, sku, changes):
		# As the connector does: an accepted change is written to the listing.
		frappe.db.set_value("Amazon Product Listing", sku, "quantity", changes["quantity"])

	def set_stock(self, quantity, read=True):
		frappe.db.set_value("Item", YELLOW, {"supplier_stock": quantity, "supplier_stock_read_at": frappe.utils.now_datetime() if read else None}, update_modified=False)

	def quantities(self):
		return {call.args[0]: call.args[1]["quantity"] for call in self.sent.call_args_list}

	def test_pool_minus_buffer_within_the_cap(self):
		gates = frappe.get_single("Sourcing Gates")
		self.assertEqual([stock.listed_quantity(pool, gates) for pool in (12, 3, 2, 100)], [10, 1, 0, 30])

	def test_pool_adds_free_bulk_stock(self):
		warehouse = get_bulk_warehouse(frappe.get_all("Company", pluck="name")[0])
		frappe.get_doc({"doctype": "Bin", "item_code": YELLOW, "warehouse": warehouse, "actual_qty": 5, "reserved_qty": 2}).db_insert()
		self.assertEqual(stock.pool([YELLOW]), {YELLOW: 15})

	def test_two_retailers_on_one_asin_both_get_it(self):
		for sku in (self.first, self.second):
			frappe.db.set_value("Amazon Product Listing", sku, "asin", "B0TESTSTOCK")
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 10, self.second: 10})
		self.set_stock(3)
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 1, self.second: 1})

	def test_nothing_sent_with_the_gate_closed(self):
		with patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": None}):
			result = stock.push_stock()
		self.sent.assert_not_called()
		self.assertEqual(result, {"sent": 0, "recorded": 2})
		pushes = frappe.get_all("Listing Stock Push", {"item": YELLOW}, ["listing", "pool", "quantity", "sent"])
		self.assertEqual(sorted((p.listing, p.pool, p.quantity, p.sent) for p in pushes), [(self.first, 12, 10, 0), (self.second, 12, 10, 0)])

	def test_sellers_own_item_is_skipped(self):
		make_item(OWN)
		make_store_listing(CUSTOMER, OWN, sku=f"{OWN}-A")
		stock.push_stock()
		self.assertNotIn(f"{OWN}-A", self.quantities())
		self.assertFalse(frappe.db.exists("Listing Stock Push", {"item": OWN}))

	def test_without_supplier_stock_the_listed_quantity_setting_is_sent(self):
		set_single("Sourcing Gates", {"listed_qty": 7})
		self.set_stock(0, read=False)
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 7, self.second: 7})
		self.assertFalse(frappe.get_all("Listing Stock Push", {"item": YELLOW, "error": ("is", "set")}))

	def test_a_sale_is_topped_back_up(self):
		set_single("Sourcing Gates", {"listed_qty": 7})
		self.set_stock(0, read=False)
		stock.push_stock()
		for sku in (self.first, self.second):
			frappe.db.set_value("Amazon Product Listing", sku, "quantity", 7)
		self.sent.reset_mock()
		self.assertEqual(stock.push_stock(), {"sent": 0, "recorded": 0})
		frappe.db.set_value("Amazon Product Listing", self.first, "quantity", 6)
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 7})

	def test_no_listed_quantity_setting_stops_the_job(self):
		set_single("Sourcing Gates", {"listed_qty": None})
		with self.assertRaisesRegex(Exception, "not set: listed_qty"):
			stock.push_stock()
		self.sent.assert_not_called()

	def test_unchanged_quantity_is_not_sent_again(self):
		stock.push_stock()
		for sku in (self.first, self.second):
			frappe.db.set_value("Amazon Product Listing", sku, "quantity", 10)
		self.sent.reset_mock()
		self.set_stock(13)
		stock.push_stock()
		self.set_stock(12)
		self.sent.reset_mock()
		self.assertEqual(stock.push_stock(), {"sent": 2, "recorded": 0})
		self.sent.reset_mock()
		self.assertEqual(stock.push_stock(), {"sent": 0, "recorded": 0})
		self.sent.assert_not_called()

	def test_a_failed_send_does_not_stop_the_others_and_is_retried(self):
		def update(sku, changes):
			if sku == self.first:
				raise Exception("Amazon refused")
			self.amazon_takes(sku, changes)

		self.sent.side_effect = update
		self.assertEqual(stock.push_stock(), {"sent": 1, "recorded": 1})
		rows = {p.listing: p for p in frappe.get_all("Listing Stock Push", {"item": YELLOW}, ["listing", "sent", "error"])}
		self.assertEqual((rows[self.first].sent, rows[self.first].error), (0, "Amazon refused"))
		self.assertEqual((rows[self.second].sent, rows[self.second].error), (1, None))
		self.sent.reset_mock()
		self.sent.side_effect = self.amazon_takes
		self.assertEqual(stock.push_stock(), {"sent": 1, "recorded": 0})
		self.assertEqual(self.quantities(), {self.first: 10})

	def test_a_failed_send_is_not_the_gate_closed_baseline(self):
		self.sent.side_effect = Exception("Amazon refused")
		stock.push_stock()
		with patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": None}):
			self.assertEqual(stock.push_stock(), {"sent": 0, "recorded": 2})

	def test_a_company_without_a_bulk_warehouse_has_no_bulk_stock(self):
		frappe.get_doc({"doctype": "Company", "company_name": "_Test No Bulk Co", "abbr": "TNB", "default_currency": "INR", "country": "India"}).insert(ignore_permissions=True)
		frappe.db.delete("Warehouse", {"company": "_Test No Bulk Co", "warehouse_name": "Bulk"})
		self.assertEqual(stock.pool([YELLOW]), {YELLOW: 12})

	def test_max_listed_qty_unset_or_zero_stops_the_job(self):
		for value in (0, None):
			set_single("Sourcing Gates", {"max_listed_qty": value})
			with self.assertRaisesRegex(Exception, "not set: max_listed_qty"):
				stock.push_stock()
		self.sent.assert_not_called()

	def test_a_zero_buffer_is_valid(self):
		set_single("Sourcing Gates", {"stock_buffer": 0})
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 12, self.second: 12})

	def applied(self, kind, sku, minutes_ago):
		frappe.get_doc({
			"doctype": "Sales Engine Proposal",
			"name": frappe.generate_hash(length=10),
			"kind": kind,
			"sku": sku,
			"customer": CUSTOMER,
			"status": "Applied",
			"modified": frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-minutes_ago),
		}).db_insert()

	def test_a_paused_listing_is_left_at_zero_until_it_is_resumed(self):
		self.applied("price_change", self.first, 10)
		self.applied("pause", self.first, 5)
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.second: 10})
		self.assertFalse(frappe.db.exists("Listing Stock Push", {"listing": self.first}))

		self.applied("resume", self.first, 1)
		self.sent.reset_mock()
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 10})

	def test_a_priced_candidate_is_listed_from_its_stock_after_the_hourly_sync(self):
		nayaglobal_price_lists.execute()
		pin_exchange_rate("USD", "INR", 80)
		pin_exchange_rate("INR", "CNY", 0.1)
		candidate = demand_checked(ball("8301"), stock=40)
		price.run(new_run())
		item = frappe.db.get_value("Sourcing Candidate Variant", {"parent": candidate.name}, "item")
		self.assertEqual(frappe.db.get_value("Item", item, "supplier_stock"), 40)
		frappe.db.set_value("Item", item, "delivered_by_supplier", 0, update_modified=False)
		listing = make_store_listing(CUSTOMER, item, sku=f"{item}-A")
		get_hooks = frappe.get_hooks

		def hooks(hook=None, *args, **kwargs):
			if hook == "supplier_stock_lookup":
				return ["sales_engine.tests.test_listing_stock.supplier_answers"]
			return get_hooks(hook, *args, **kwargs)

		with patch("frappe.get_hooks", side_effect=hooks), patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": None}):
			stock_sync.sync_supplier_stock()
		self.sent.assert_not_called()
		push = frappe.get_all("Listing Stock Push", {"item": item}, ["listing", "pool", "quantity", "sent"])
		self.assertEqual([(p.listing, p.pool, p.quantity, p.sent) for p in push], [(listing, 25, 23, 0)])


def supplier_answers(supplier, ids):
	return {supplier_product_id: 25 for supplier_product_id in ids}
