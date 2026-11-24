from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import price
from sales_engine.tests.sourcing_fixtures import gated, new_run, no_commit, product, set_single, set_up_store, variant

LANDED = 270.30


def flat_fee(_price):
	return 88.0


def banded_fee(at):
	return 88.0 if at <= 1000 else 88.0 + 0.125 * at


class TestSourcingPrice(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		self.gates = frappe.get_single("Sourcing Gates")

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_worked_example_launches_at_609(self):
		launch, _ = price.launch_price(649, flat_fee, LANDED, 18, self.gates)
		self.assertEqual(launch, 609)
		m = price.margins(609, 88, LANDED, 18, self.gates)
		self.assertEqual((m["gross"], m["gross_pct"]), (157.8, 30.58))
		self.assertEqual((m["net"], m["net_pct"]), (122.0, 23.64))
		self.assertEqual(price.up9(price.floor_price(88, LANDED, 18, self.gates)), 529)

	def test_more_expensive_than_amazon_is_refused(self):
		self.assertEqual(price.launch_price(399, flat_fee, LANDED, 18, self.gates), (None, "more expensive than Amazon"))

	def test_dead_zone_moves_to_999(self):
		launch, _ = price.launch_price(1158, banded_fee, LANDED, 18, self.gates)
		self.assertEqual(launch, 999)

	def test_a_failed_fee_estimate_is_not_enough_data(self):
		self.assertEqual(price.launch_price(649, lambda _p: None, LANDED, 18, self.gates), (None, "not enough data: Amazon fees"))

	def test_duty_is_needed_only_when_buying_fob(self):
		estimate = {"unit": {"total": 230.0}, "duty": None}
		self.gates.workstream = "Buy FOB"
		total, _, missing = price.landed_cost(estimate, self.gates)
		self.assertEqual((total, missing), (None, "duty"))
		self.gates.workstream = "Delivered duty paid"
		total, lines, missing = price.landed_cost(estimate, self.gates)
		self.assertEqual((total, missing), (245.0, None))
		self.assertNotIn("duty", lines)

	def test_missing_gst_rate_is_not_enough_data(self):
		candidate = gated(product("5001", [variant("51", "Red")]))
		candidate.status = "Demand checked"
		candidate.variants[0].update({"asin": "B0RED", "buy_box": 649})
		candidate.save(ignore_permissions=True)
		with (
			patch("sales_engine.sourcing.price.nayaglobal.cost_estimate", return_value={"unit": {"total": 230.0}, "duty": None}),
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
		):
			price.run(new_run())
		candidate.reload()
		self.assertIn("not enough data: GST", [row.reason for row in candidate.checks if row.step == "price"])
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))

	def test_run_prices_a_variant_and_hides_net_from_the_check(self):
		gates = frappe.get_single("Sourcing Gates")
		gates.append("gst_rates", {"category": "pet-supplies", "rate": 18})
		gates.save(ignore_permissions=True)
		set_single("Sourcing Gates", {"globali_per_unit": 40.30})
		candidate = gated(product("5002", [variant("52", "Red")]))
		candidate.status = "Demand checked"
		candidate.variants[0].update({"asin": "B0RED", "buy_box": 649})
		candidate.save(ignore_permissions=True)
		with (
			patch("sales_engine.sourcing.price.nayaglobal.cost_estimate", return_value={"unit": {"total": 230.0}, "duty": None}),
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
		):
			price.run(new_run())
		candidate.reload()
		row = candidate.variants[0]
		self.assertEqual(candidate.status, "Priced")
		self.assertEqual((row.landed_cost, row.launch_price, row.gross_margin_pct), (LANDED, 609, 30.58))
		margin_reasons = " ".join(r.reason for r in candidate.checks if r.check == "Margin")
		self.assertNotIn("23.6", margin_reasons)
