from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import demand
from sales_engine.tests.sourcing_fixtures import CUSTOMER, gated, new_run, no_commit, product, set_up_store, variant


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
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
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

	def lens_card(self, offer_id, rows, matches):
		candidate = gated(product(offer_id, [variant(v, "Red") for v in rows]))
		candidate.status = "Matched"
		for row in candidate.variants:
			row.update(rows[row.variant_id])
		for asin, photo_of in matches:
			candidate.append("matches", {"asin": asin, "group_photo": f"https://img.example.test/{photo_of}.jpg"})
		candidate.save(ignore_permissions=True)
		return candidate

	def test_a_new_listing_variant_is_judged_on_its_groups_best_similar_item(self):
		candidate = self.lens_card("6006", {"60061": {"new_listing": 1}, "60062": {"new_listing": 1}}, [("B0SIMA", "60061"), ("B0SIMB", "60061"), ("B0SIMC", "60062")])
		products = {"B0SIMA": keepa_product(monthly_sold=150, bsr=30000), "B0SIMB": keepa_product(monthly_sold=400, bsr=5000), "B0SIMC": keepa_product(monthly_sold=250, bsr=2000)}
		with patch("sales_engine.sourcing.demand.get_products", return_value=products) as keepa:
			demand.run(new_run())
		self.assertEqual(sorted(keepa.call_args.args[0]), ["B0SIMA", "B0SIMB", "B0SIMC"])
		candidate.reload()
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["60061"].similar_asin, rows["60061"].bsr, rows["60061"].lane), ("B0SIMB", 5000, "new"))
		self.assertEqual((rows["60062"].similar_asin, rows["60062"].bsr, rows["60062"].lane), ("B0SIMC", 2000, "new"))
		self.assertEqual(candidate.status, "Demand checked")

	def test_unmatched_variant_judged_on_the_family(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Keepa Connector Settings", {"keepa_default_domain": 10})
		weak = self.lens_card("6007", {"60071": {"asin": "B0OWNA"}, "60072": {"asin": "B0OWNB"}, "60073": {"new_listing": 1}}, [("B0SIMA", "60073")])
		strong = self.lens_card("6008", {"60081": {"asin": "B0OWNC"}, "60082": {"new_listing": 1}}, [("B0SIMB", "60082")])
		products = {
			"B0OWNA": keepa_product(monthly_sold=50, bsr=3000),
			"B0OWNB": keepa_product(monthly_sold=300, bsr=9000),
			"B0OWNC": keepa_product(monthly_sold=300, bsr=2000),
			"B0SIMA": keepa_product(monthly_sold=400, bsr=1000),
			"B0SIMB": keepa_product(monthly_sold=50, bsr=1000),
		}
		with patch("sales_engine.sourcing.demand.get_products", return_value=products) as keepa:
			demand.run(new_run())
		self.assertEqual(sorted(keepa.call_args.args[0]), ["B0OWNA", "B0OWNB", "B0OWNC"])

		weak.reload()
		rows = {row.variant_id: row for row in weak.variants}
		self.assertEqual((rows["60072"].lane, rows["60072"].similar_asin, rows["60072"].passed), ("proven", None, 1))
		self.assertEqual((rows["60073"].similar_asin, rows["60073"].bsr, rows["60073"].lane, rows["60073"].passed), ("B0OWNA", 3000, "new", 0))
		reason = next(c.reason for c in weak.checks if c.check == "Demand" and c.variant_id == "60073")
		self.assertEqual(reason, "no demand for this variant on its own: family ASIN B0OWNA: 50 sold a month is below 100")
		self.assertEqual(weak.status, "Demand checked")

		strong.reload()
		rows = {row.variant_id: row for row in strong.variants}
		self.assertEqual((rows["60082"].similar_asin, rows["60082"].monthly_sold, rows["60082"].lane, rows["60082"].passed), ("B0OWNC", 300, "new", 1))
		reason = next(c.reason for c in strong.checks if c.check == "Demand" and c.variant_id == "60082")
		self.assertEqual(reason, "family ASIN B0OWNC: 300 sold a month, BSR 2000, new")
