from unittest.mock import patch

import frappe
from alaiy_os_commerce import nayaglobal_prices, pricing, pricing_engine
from alaiy_os_commerce.patches.v0 import nayaglobal_price_lists
from alaiy_os_commerce.tests.utils import pin_exchange_rate
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import price
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import (
	CATEGORY,
	CUSTOMER,
	SUPPLIER,
	gated,
	new_run,
	no_commit,
	product,
	set_up_store,
	variant,
)

OTHER_RETAILER = "_Test Sourcing Retailer Two"


def ball(offer_id, amount=1.00, currency="usd", weight=0.08, size=(5, 5, 5)):
	red = variant(f"{offer_id}1", "Red", weight=weight, size=size)
	red["price"] = {"amount": amount, "currency": currency}
	return product(offer_id, [red])


def demand_checked(item, customer=CUSTOMER, **row):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": customer,
		"offer_id": item["id"],
		"category": CATEGORY,
		"status": "Demand checked",
		"product_data": frappe.as_json(item),
		"variants": [{"variant_id": v["id"], "options": frappe.as_json(v["options"]), "passed": 1, "asin": "B0RED", **row} for v in item["variants"]],
	}).insert(ignore_permissions=True)


class TestSourcingPrice(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		nayaglobal_price_lists.execute()
		pin_exchange_rate("USD", "INR", 80)
		pin_exchange_rate("INR", "CNY", 0.1)

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def priced(self, item, **row):
		candidate = demand_checked(item, **row)
		price.run(new_run())
		candidate.reload()
		return candidate

	def reasons(self, candidate):
		return [c.reason for c in candidate.checks if c.step == "price"]

	def test_variant_is_priced_by_the_formula(self):
		candidate = self.priced(ball("8101"))
		row = candidate.variants[0]
		self.assertEqual(candidate.status, "Priced")
		self.assertAlmostEqual(row.nlc, 407.80, 2)
		self.assertAlmostEqual(row.sv, 507.34, 2)
		self.assertAlmostEqual(row.svc, 577.34, 2)
		self.assertAlmostEqual(row.sva, 721.68, 2)
		self.assertEqual(row.asp, 902)
		self.assertEqual(self.reasons(candidate), ["ASP ₹902 is under the ₹1,000 cap"])

	def test_asp_at_the_cap_fails(self):
		candidate = self.priced(ball("8102", amount=2.00))
		self.assertEqual(candidate.variants[0].asp, 1242)
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 0))
		self.assertEqual(self.reasons(candidate), ["ASP ₹1,242 is above the ₹1,000 cap"])
		self.assertFalse(candidate.variants[0].item)

		just_under = self.priced(ball("8103", amount=1.286088))
		self.assertEqual((just_under.variants[0].asp, just_under.status), (999, "Priced"))
		at_the_cap = self.priced(ball("8104", amount=1.286382))
		self.assertEqual((at_the_cap.variants[0].asp, at_the_cap.status), (1000, "Stopped"))
		self.assertEqual(self.reasons(at_the_cap), ["ASP ₹1,000 is above the ₹1,000 cap"])

	def test_asp_above_the_buy_box_passes_with_the_gap(self):
		candidate = self.priced(ball("8105"), buy_box=693)
		row = candidate.variants[0]
		self.assertEqual((candidate.status, row.buy_box_gap), ("Priced", 209))
		self.assertEqual(price.buy_box_message(row), "ASP ₹902 is ₹209 above the Buy Box ₹693")
		self.assertEqual(self.reasons(candidate), ["ASP ₹902 is ₹209 above the Buy Box ₹693"])

		paise = self.priced(ball("8116"), buy_box=692.6)
		self.assertEqual(price.buy_box_message(paise.variants[0]), "ASP ₹902 is ₹209 above the Buy Box ₹693")
		half = self.priced(ball("8118"), buy_box=692.5)
		self.assertEqual(price.buy_box_message(half.variants[0]), "ASP ₹902 is ₹209 above the Buy Box ₹693")
		close = self.priced(ball("8119"), buy_box=901.6)
		self.assertIsNone(price.buy_box_message(close.variants[0]))
		self.assertEqual(self.reasons(close), ["ASP ₹902 is under the ₹1,000 cap"])

		under = self.priced(ball("8106"), buy_box=949)
		self.assertEqual((under.status, under.variants[0].buy_box_gap, price.buy_box_message(under.variants[0])), ("Priced", 0, None))

	def test_priced_variant_gets_its_item(self):
		candidate = self.priced(ball("8107"))
		row = candidate.variants[0]
		self.assertTrue(row.item)
		item = frappe.db.get_value("Item", row.item, ["supplier", "supplier_product_id", "supplier_cost", "supplier_cost_currency", "valuation_rate"], as_dict=True)
		self.assertEqual((item.supplier, item.supplier_product_id, item.supplier_cost, item.supplier_cost_currency), (SUPPLIER, "81071", 1.0, "USD"))
		self.assertAlmostEqual(item.valuation_rate, 407.80, 2)
		self.assertEqual(frappe.parse_json(frappe.db.get_value("Item", row.item, "supplier_options")), ["Color"])

		price.run(new_run())
		self.assertEqual(frappe.db.count("Item", {"supplier": SUPPLIER, "supplier_product_id": "81071"}), 1)

	def test_card_prices_are_the_item_prices(self):
		pin_exchange_rate("USD", "INR", 81)
		pin_exchange_rate("USD", "CNY", 8)
		candidate = self.priced(ball("8120"))
		row = candidate.variants[0]
		self.assertAlmostEqual(row.sva, pricing.get_item_rate(nayaglobal_prices.INDIA, row.item), 2)
		self.assertEqual(row.asp, pricing.get_item_rate(nayaglobal_prices.AMAZON, row.item))

	def test_card_prices_are_the_item_prices_to_the_paisa(self):
		for offer_id, rate in (("8121", 81.2367), ("8122", 79.98765), ("8123", 83.33333)):
			pin_exchange_rate("USD", "INR", rate)
			candidate = self.priced(ball(offer_id, amount=1.13))
			row = candidate.variants[0]
			self.assertEqual(round(row.sva, 2), pricing.get_item_rate(nayaglobal_prices.INDIA, row.item), rate)
			self.assertEqual(row.asp, pricing.get_item_rate(nayaglobal_prices.AMAZON, row.item), rate)

	def test_a_stopped_or_failed_variant_gets_no_item(self):
		item = ball("8108")
		dear = variant("81082", "Blue", weight=0.08, size=(5, 5, 5))
		dear["price"] = {"amount": 2.00, "currency": "usd"}
		item["variants"].append(dear)
		candidate = self.priced(item)
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual(candidate.status, "Priced")
		self.assertTrue(rows["81081"].item)
		self.assertEqual((rows["81082"].passed, rows["81082"].item), (0, None))

	def test_second_retailer_reuses_the_item(self):
		if not frappe.db.exists("Customer", OTHER_RETAILER):
			frappe.get_doc({"doctype": "Customer", "customer_name": OTHER_RETAILER, "customer_type": "Company"}).insert(ignore_permissions=True)
		first = self.priced(ball("8109"))
		second = demand_checked(ball("8109"), customer=OTHER_RETAILER)
		price.price_candidate(second, frappe.get_single("Sourcing Gates"))
		second.save(ignore_permissions=True)
		self.assertEqual(second.status, "Priced")
		self.assertEqual(second.variants[0].item, first.variants[0].item)
		self.assertEqual(frappe.db.count("Item", {"supplier": SUPPLIER, "supplier_product_id": "81091"}), 1)

	def test_price_not_in_usd_is_not_enough_data(self):
		for offer_id, item in (("8110", ball("8110", currency="cny")), ("8111", ball("8111", amount=None))):
			candidate = self.priced(item)
			self.assertEqual((candidate.status, candidate.retry, candidate.stopped_step), ("Stopped", 1, "price"), offer_id)
			self.assertEqual(self.reasons(candidate), ["not enough data: price"])
			self.assertFalse(candidate.variants[0].nlc)

	def test_size_only_prices_by_volume(self):
		candidate = self.priced(ball("8112", weight=None, size=(30, 20, 10)))
		self.assertAlmostEqual(candidate.variants[0].nlc, 2309.56, 2)
		self.assertEqual((candidate.status, candidate.variants[0].asp), ("Stopped", 4599))

		bulky = self.priced(ball("8113", weight=0.05, size=(10, 10, 10)))
		# y = 10 x 10 x 10 / 5000 = 0.2 kg: 21.87 x 8 + 1698 x 0.2 + 97
		self.assertAlmostEqual(bulky.variants[0].nlc, 611.56, 2)

		through_gates = gated(ball("8117", weight=None, size=(5, 5, 5)))
		self.assertEqual(through_gates.status, "Shortlisted")
		through_gates.status = "Demand checked"
		through_gates.save(ignore_permissions=True)
		price.run(new_run())
		through_gates.reload()
		# y = 5 x 5 x 5 / 5000 = 0.025 kg: 21.87 x 8 + 1698 x 0.025 + 97
		self.assertAlmostEqual(through_gates.variants[0].nlc, 314.41, 2)
		self.assertEqual((through_gates.status, through_gates.variants[0].asp), ("Priced", 767))
		self.assertTrue(through_gates.variants[0].item)

		neither = self.priced(ball("8114", weight=None, size=None))
		self.assertEqual((neither.status, neither.retry), ("Stopped", 1))
		self.assertEqual(self.reasons(neither), ["not enough data: weight or size"])

	def test_no_amazon_price_rule_stops_the_step(self):
		candidate = demand_checked(ball("8117"))
		frappe.delete_doc("Price List Rule", frappe.db.get_value("Price List Rule", {"price_list": "NayaGlobal India Amazon"}), force=True)
		self.assertRaisesRegex(NotSet, "^not set: NayaGlobal India Amazon rule$", price.run, new_run())
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, "status"), "Demand checked")

	def test_no_exchange_rate_stops_the_step(self):
		candidate = demand_checked(ball("8115"))
		for pair in (("INR", "CNY"), ("CNY", "INR")):
			frappe.db.delete("Currency Exchange", {"from_currency": pair[0], "to_currency": pair[1]})
		with patch.object(pricing_engine, "get_exchange_rate", return_value=0):
			self.assertRaisesRegex(NotSet, "^not set: INR to CNY rate$", price.run, new_run())
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, "status"), "Demand checked")

		for pair in (("USD", "INR"), ("INR", "USD")):
			frappe.db.delete("Currency Exchange", {"from_currency": pair[0], "to_currency": pair[1]})
		with patch.object(pricing, "get_exchange_rate", return_value=0):
			self.assertRaisesRegex(NotSet, "^not set: USD to INR rate$", price.run, new_run())
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, "status"), "Demand checked")
