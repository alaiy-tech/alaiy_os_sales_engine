from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import price
from sales_engine.tests.sourcing_fixtures import designed, gated, new_run, no_commit, product, set_single, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user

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

	def test_a_manual_landed_cost_replaces_the_estimate(self):
		gates = frappe.get_single("Sourcing Gates")
		gates.append("gst_rates", {"category": "pet-supplies", "rate": 18})
		gates.save(ignore_permissions=True)
		candidate = gated(product("5002", [variant("52", "Red")]))
		candidate.status = "Demand checked"
		candidate.variants[0].update({"asin": "B0RED", "buy_box": 649, "manual_landed_cost": LANDED})
		candidate.save(ignore_permissions=True)
		with (
			patch("sales_engine.sourcing.price.nayaglobal.cost_estimate") as estimate,
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
		):
			price.run(new_run())
		estimate.assert_not_called()
		candidate.reload()
		row = candidate.variants[0]
		self.assertEqual((row.landed_cost, row.launch_price, row.gross_margin_pct), (LANDED, 609, 30.58))
		self.assertEqual(frappe.parse_json(row.cost_lines), {"manual entry": LANDED})

	def test_a_launch_price_that_fails_the_gates_is_refused(self):
		def stepped_fee(at):
			return 200.0 if 500 < at < 600 else 40.0

		self.assertEqual(price.launch_price(600, stepped_fee, 280, 18, self.gates), (None, "the margin gates fail at ₹569"))

	def test_a_missing_competitor_price_with_offers_is_not_enough_data(self):
		gates = frappe.get_single("Sourcing Gates")
		gates.append("gst_rates", {"category": "pet-supplies", "rate": 18})
		gates.save(ignore_permissions=True)
		candidate = gated(product("5003", [variant("53", "Red")]))
		candidate.status = "Demand checked"
		candidate.variants[0].update({"asin": "B0RED", "buy_box": 0, "lowest_new": 0, "offers": 4, "missing": '["buy_box", "lowest_new"]'})
		candidate.save(ignore_permissions=True)
		with (
			patch("sales_engine.sourcing.price.nayaglobal.cost_estimate", return_value={"unit": {"total": 230.0}, "duty": None}),
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
		):
			price.run(new_run())
		candidate.reload()
		self.assertIn("not enough data: competitor price", [row.reason for row in candidate.checks if row.step == "price"])

	def test_a_gap_design_is_priced_at_the_floor_with_fees_from_the_similar_item(self):
		gates = frappe.get_single("Sourcing Gates")
		gates.append("gst_rates", {"category": "pet-supplies", "rate": 18})
		gates.save(ignore_permissions=True)
		set_single("Sourcing Gates", {"globali_per_unit": 40.30})
		candidate = gated(product("5004", [variant("54", "Red"), variant("55", "Blue")]))
		candidate = designed(candidate, [("D1", "Red ball", "Gap", ["54"]), ("D2", "Blue ball", "Matched", ["55"])])
		candidate.status = "Demand checked"
		rows = {row.variant_id: row for row in candidate.variants}
		rows["54"].update({"similar_asin": "B0SIMB", "missing": '["buy_box", "lowest_new"]', "offers": 3})
		rows["55"].update({"asin": "B0BLUE", "buy_box": 693, "lowest_new": 693, "offers": 3})
		candidate.save(ignore_permissions=True)
		with (
			patch("sales_engine.sourcing.price.nayaglobal.cost_estimate", return_value={"unit": {"total": 230.0}, "duty": None}),
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0) as fee,
		):
			price.run(new_run())
		candidate.reload()
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((candidate.status, rows["54"].launch_price), ("Priced", 529))
		self.assertEqual({call.args[0] for call in fee.call_args_list}, {"B0SIMB", "B0BLUE"})
		self.assertIn("undercuts ₹693", [c.reason for c in candidate.checks if c.step == "price" and c.variant_id == "55"][0])

	def amazon_store(self):
		from sales_engine.tests.sourcing_fixtures import STORE

		if not frappe.db.exists("Amazon Connection", STORE):
			frappe.get_doc({"doctype": "Amazon Connection", "name": STORE, "connection_id": STORE, "primary_marketplace": "A21TJRUUN4KGV"}).db_insert()
		gates = frappe.get_single("Sourcing Gates")
		gates.append("weight_bands", {"max_kg": 1, "fee": 55})
		gates.save(ignore_permissions=True)
		return frappe.get_single("Sourcing Gates")

	def test_the_amazon_fee_comes_from_amazons_fees_api(self):
		gates = self.amazon_store()
		quote = {"payload": {"FeesEstimateResult": {"Status": "Success", "FeesEstimate": {"TotalFeesEstimate": {"Amount": 118.0, "CurrencyCode": "INR"}}}}}
		with patch("sales_engine.sourcing.amazon.SpApiClient") as client:
			client.return_value.post.return_value = quote
			self.assertEqual(price.amazon_fee("B0SIMB", 529, 0.3, gates), 173.0)
		path = client.return_value.post.call_args.args[0]
		body = client.return_value.post.call_args.kwargs["body"]["FeesEstimateRequest"]
		self.assertEqual(path, "/products/fees/v0/items/B0SIMB/feesEstimate")
		self.assertEqual((body["MarketplaceId"], body["PriceToEstimateFees"]["ListingPrice"]), ("A21TJRUUN4KGV", {"Amount": 529, "CurrencyCode": "INR"}))

	def test_an_amazon_fee_error_is_not_enough_data(self):
		gates = self.amazon_store()
		refused = {"payload": {"FeesEstimateResult": {"Status": "ClientError", "Error": {"Message": "invalid ASIN"}}}}
		with patch("sales_engine.sourcing.amazon.SpApiClient") as client:
			client.return_value.post.return_value = refused
			self.assertIsNone(price.amazon_fee("B0BAD", 529, 0.3, gates))

	def priced(self, status, rank=0, failed_variant=None, manual=0):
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
		candidate.status = status
		candidate.rank = rank
		candidate.variants[0].manual_landed_cost = manual
		if failed_variant:
			candidate.variants[0].passed = 0
			candidate.append("checks", {"step": "price", "check": "Price", "result": "fail", "reason": "more expensive than Amazon", "variant_id": failed_variant})
			candidate.stopped_step = "price"
			candidate.stop_reason = "52: more expensive than Amazon"
		candidate.save(ignore_permissions=True)
		return candidate

	def test_setting_a_landed_cost_reprices_a_shown_product_and_keeps_its_rank(self):
		candidate = self.priced("Shown", rank=3)
		with patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0):
			price.set_landed_cost(candidate.name, "52", 200)
		candidate.reload()
		self.assertEqual((candidate.status, candidate.rank, candidate.variants[0].landed_cost), ("Shown", 3, 200))
		self.assertEqual(frappe.parse_json(candidate.variants[0].cost_lines), {"manual entry": 200})

	def test_a_product_stopped_at_price_can_pass_again(self):
		candidate = self.priced("Stopped", failed_variant="52")
		with patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0):
			price.set_landed_cost(candidate.name, "52", 200)
		candidate.reload()
		self.assertEqual((candidate.status, candidate.variants[0].passed, candidate.stopped_step or None), ("Priced", 1, None))
		self.assertNotIn("fail", [c.result for c in candidate.checks if c.step == "price"])

	def test_a_shown_product_that_now_fails_is_stopped(self):
		candidate = self.priced("Shown", rank=1)
		with patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0):
			price.set_landed_cost(candidate.name, "52", 900)
		candidate.reload()
		self.assertEqual((candidate.status, candidate.stopped_step), ("Stopped", "price"))

	def test_clearing_goes_back_to_the_estimate(self):
		candidate = self.priced("Priced", manual=200)
		with (
			patch("sales_engine.sourcing.price.nayaglobal.cost_estimate", return_value={"unit": {"total": 230.0}, "duty": None}) as estimate,
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
		):
			price.set_landed_cost(candidate.name, "52", "")
		estimate.assert_called_once()
		candidate.reload()
		self.assertEqual((candidate.variants[0].manual_landed_cost, candidate.variants[0].landed_cost), (0, LANDED))

	def test_only_admin_may_set_it(self):
		candidate = self.priced("Shown", rank=1)
		frappe.set_user(make_user("Operations"))
		try:
			with self.assertRaises(frappe.PermissionError):
				price.set_landed_cost(candidate.name, "52", 200)
		finally:
			frappe.set_user("Administrator")

	def test_refused_before_pricing_or_after_a_decision(self):
		for status in ("Matched", "Approved"):
			candidate = self.priced(status)
			with self.assertRaisesRegex(frappe.ValidationError, status):
				price.set_landed_cost(candidate.name, "52", 200)

	def test_a_zero_or_negative_amount_is_refused(self):
		candidate = self.priced("Priced")
		for amount in (0, -1):
			with self.assertRaises(frappe.ValidationError):
				price.set_landed_cost(candidate.name, "52", amount)
