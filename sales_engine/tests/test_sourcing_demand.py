from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import demand
from sales_engine.tests.sourcing_fixtures import CUSTOMER, new_run, no_commit, set_up_store


def keepa_product(monthly_sold=300, bsr=9800, offers=4, rating=45, reviews=1200, new_price=64900):
	current = [-1] * 19
	current[1], current[3], current[11], current[16], current[17] = new_price, bsr, offers, rating, reviews
	return {"monthlySold": monthly_sold, "stats": {"current": current}}


def matched(offer_id, asins):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": "Matched",
		"variants": [{"variant_id": f"{offer_id}-{n}", "asin": asin, "passed": 1} for n, asin in enumerate(asins)],
	}).insert(ignore_permissions=True)


class TestSourcingDemand(IntegrationTestCase):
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
		frappe.clear_document_cache("Keepa Connector Settings", "Keepa Connector Settings")

	def test_keepa_minus_one_is_missing(self):
		self.assertIsNone(demand.read(keepa_product(bsr=-1))["bsr"])
		candidate = matched("6001", ["B0A"])
		with patch("sales_engine.sourcing.demand.get_products", return_value={"B0A": keepa_product(bsr=-1)}):
			demand.run(new_run())
		candidate.reload()
		self.assertEqual([row.result for row in candidate.checks if row.check == "Demand"], ["not enough data"])
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))

	def test_read_takes_keepa_current_figures(self):
		self.assertEqual(demand.read(keepa_product()), {"bsr": 9800, "monthly_sold": 300, "rating": 4.5, "reviews": 1200, "offers": 4, "lowest_new": 649.0})

	def test_lane_proven_and_under_served(self):
		self.assertEqual(demand.lane({"monthly_sold": 250, "offers": 9}, self.gates), "proven")
		self.assertEqual(demand.lane({"monthly_sold": 120, "offers": 3}, self.gates), "under-served")
		self.assertEqual(demand.lane({"monthly_sold": 120, "offers": 9}, self.gates), "other")

	def test_one_keepa_call_for_all_candidates(self):
		first, second = matched("6002", ["B0SAME"]), matched("6003", ["B0SAME"])
		run = new_run()
		with patch("sales_engine.sourcing.demand.get_products", return_value={"B0SAME": keepa_product()}) as keepa:
			demand.run(run)
		keepa.assert_called_once_with(["B0SAME"])
		self.assertEqual(run.keepa_asins, 1)
		for candidate in (first, second):
			candidate.reload()
			self.assertEqual(candidate.status, "Demand checked")
			self.assertEqual((candidate.variants[0].monthly_sold, candidate.variants[0].lane), (300, "proven"))

	def test_keepa_must_read_amazon_in(self):
		from sales_engine.sourcing.common import NotSet
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Keepa Connector Settings", {"keepa_default_domain": 1})
		matched("6004", ["B0A"])
		with patch("sales_engine.sourcing.demand.get_products") as keepa, self.assertRaises(NotSet):
			demand.run(new_run())
		keepa.assert_not_called()

	def test_bsr_alone_when_monthly_sold_is_not_required(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Sourcing Gates", {"require_monthly_sold": 0})
		candidate = matched("6005", ["B0B"])
		with patch("sales_engine.sourcing.demand.get_products", return_value={"B0B": keepa_product(monthly_sold=-1, bsr=9800)}):
			demand.run(new_run())
		candidate.reload()
		row = [r for r in candidate.checks if r.check == "Demand"][0]
		self.assertEqual(row.result, "pass")
		self.assertIn("monthly sold not given: judged on BSR only", row.reason)
		self.assertEqual(candidate.status, "Demand checked")

	def test_a_gap_design_is_judged_on_its_own_best_similar_item(self):
		candidate = frappe.get_doc({
			"doctype": "Sourcing Candidate",
			"customer": CUSTOMER,
			"offer_id": "6006",
			"status": "Matched",
			"new_listing": 1,
			"designs": [{"design": "D1", "label": "Chicken", "outcome": "Gap"}, {"design": "D2", "label": "Duck", "outcome": "Gap"}],
			"matches": [{"asin": "B0SIMA", "design": "D1"}, {"asin": "B0SIMB", "design": "D1"}, {"asin": "B0SIMC", "design": "D2"}],
			"variants": [{"variant_id": "6006-1", "design": "D1", "passed": 1}, {"variant_id": "6006-2", "design": "D2", "passed": 1}],
		}).insert(ignore_permissions=True)
		products = {
			"B0SIMA": keepa_product(monthly_sold=150, bsr=30000),
			"B0SIMB": keepa_product(monthly_sold=400, bsr=5000),
			"B0SIMC": keepa_product(monthly_sold=250, bsr=2000),
		}
		with patch("sales_engine.sourcing.demand.get_products", return_value=products) as keepa:
			demand.run(new_run())
		self.assertEqual(sorted(keepa.call_args.args[0]), ["B0SIMA", "B0SIMB", "B0SIMC"])
		candidate.reload()
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["6006-1"].similar_asin, rows["6006-1"].bsr, rows["6006-1"].lane), ("B0SIMB", 5000, "new"))
		self.assertEqual((rows["6006-2"].similar_asin, rows["6006-2"].bsr, rows["6006-2"].lane), ("B0SIMC", 2000, "new"))
		self.assertEqual(candidate.status, "Demand checked")

	def test_a_mixed_card_reads_matched_variants_on_their_own_asin(self):
		candidate = frappe.get_doc({
			"doctype": "Sourcing Candidate",
			"customer": CUSTOMER,
			"offer_id": "6007",
			"status": "Matched",
			"new_listing": 1,
			"designs": [{"design": "D1", "label": "Ball", "outcome": "Matched"}, {"design": "D2", "label": "Duck", "outcome": "Gap"}],
			"matches": [{"asin": "B0OWN", "design": "D1"}, {"asin": "B0SIMA", "design": "D2"}],
			"variants": [{"variant_id": "6007-1", "design": "D1", "asin": "B0OWN", "passed": 1}, {"variant_id": "6007-2", "design": "D2", "passed": 1}],
		}).insert(ignore_permissions=True)
		products = {"B0OWN": keepa_product(monthly_sold=300), "B0SIMA": keepa_product(monthly_sold=150, bsr=20000)}
		with patch("sales_engine.sourcing.demand.get_products", return_value=products) as keepa:
			demand.run(new_run())
		self.assertEqual(sorted(keepa.call_args.args[0]), ["B0OWN", "B0SIMA"])
		candidate.reload()
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["6007-1"].lane, rows["6007-1"].similar_asin), ("proven", None))
		self.assertEqual((rows["6007-2"].lane, rows["6007-2"].similar_asin), ("new", "B0SIMA"))
