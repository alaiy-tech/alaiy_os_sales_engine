from unittest.mock import patch

import frappe
from alaiy_os_commerce.supplier_item import get_bulk_warehouse
from alaiy_os_commerce.tests.listing_helpers import make_customer, make_item, make_store_listing
from frappe.tests import IntegrationTestCase

from sales_engine.listing import stock
from sales_engine.tests.sourcing_fixtures import CUSTOMER, SUPPLIER, no_commit, set_single, set_up_store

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
		self.update = patch(f"{LISTINGS}.update_listing")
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

	def test_unread_stock_lists_zero(self):
		self.set_stock(0, read=False)
		stock.push_stock()
		self.assertEqual(self.quantities(), {self.first: 0, self.second: 0})
		self.assertFalse(frappe.get_all("Listing Stock Push", {"item": YELLOW, "error": ("is", "set")}))

	def test_unchanged_quantity_is_not_sent_again(self):
		stock.push_stock()
		self.sent.reset_mock()
		self.set_stock(13)
		stock.push_stock()
		self.set_stock(12)
		self.sent.reset_mock()
		self.assertEqual(stock.push_stock(), {"sent": 2, "recorded": 0})
		self.sent.reset_mock()
		self.assertEqual(stock.push_stock(), {"sent": 0, "recorded": 0})
		self.sent.assert_not_called()
