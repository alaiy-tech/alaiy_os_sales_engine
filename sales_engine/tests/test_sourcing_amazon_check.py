from datetime import datetime
from unittest.mock import patch

import frappe
from alaiy_os_commerce import pricing
from alaiy_os_commerce.patches.v0 import nayaglobal_price_lists
from alaiy_os_commerce.tests.utils import pin_exchange_rate
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import demand, match, price
from sales_engine.sourcing import run as sourcing_run
from sales_engine.tests.sourcing_fixtures import gated, new_run, no_commit, product, set_single, set_up_store, variant



def priced_variant(variant_id, colour):
	row = variant(variant_id, colour, weight=0.08, size=(5, 5, 5))
	row["price"] = {"amount": 1.00, "currency": "usd"}
	return row


BALL = product("7101", [priced_variant("71", "Red"), priced_variant("72", "Blue")])


class TestSourcingAmazonCheck(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		nayaglobal_price_lists.execute()
		pin_exchange_rate("USD", "INR", 80)
		pin_exchange_rate("INR", "CNY", 0.1)
		self.candidate = gated(BALL)
		frappe.db.delete("Sourcing Run")

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		for doctype in ("Sales Engine Settings", "Supplier Catalogue API Settings", "Sourcing Gates", "Keepa Connector Settings"):
			frappe.clear_document_cache(doctype, doctype)

	def test_off_sends_every_passing_variant_to_pricing_as_a_new_listing(self):
		set_single("Sales Engine Settings", {"lens_country": "", "match_max_images": 0})
		set_single("Keepa Connector Settings", {"keepa_default_domain": 1})
		run = new_run(check_amazon=0)
		with (
			patch("sales_engine.sourcing.lens.search") as lens,
			patch("sales_engine.sourcing.claude.ask") as ask,
			patch("sales_engine.sourcing.demand.get_products") as keepa,
		):
			match.run(run)
			demand.run(run)
		lens.assert_not_called()
		ask.assert_not_called()
		keepa.assert_not_called()
		self.candidate.reload()
		self.assertEqual((self.candidate.status, self.candidate.new_listing), ("Demand checked", 1))
		for row in self.candidate.variants:
			self.assertEqual((row.new_listing, row.lane), (1, "new"))
		skipped = [(c.variant_id, c.result, c.reason) for c in self.candidate.checks if c.step == "match"]
		self.assertEqual(skipped, [(v["id"], "pass", "skipped: Amazon check off; new listing under the retailer's brand") for v in BALL["variants"]])
		summary = frappe.parse_json(run.summary)
		self.assertEqual([summary["match"].get(key, 0) for key in ("lens_searches", "claude_calls")], [0, 0])
		self.assertEqual(summary.get("demand", {}).get("keepa_calls", 0), 0)
		progress = frappe.parse_json(run.progress)
		self.assertEqual((progress["match"]["skipped"], progress["demand"]["skipped"]), ("Amazon check off", "Amazon check off"))
		self.assertEqual(progress["match"]["done"], 1)

		price.run(run)
		self.candidate.reload()
		self.assertEqual((self.candidate.status, self.candidate.stop_reason), ("Priced", None))
		self.assertTrue(all(row.passed and not row.buy_box and row.asp for row in self.candidate.variants))

	def test_start_defaults_off_and_one_turns_it_on(self):
		steps = ("pull", "gates", "match", "demand", "price", "rank")
		seen = []
		with patch("frappe.sendmail"):
			patches = [patch(f"sales_engine.sourcing.{step}.run", side_effect=lambda run: seen.append(run.check_amazon)) for step in steps]
			for p in patches:
				p.start()
			try:
				off = frappe.get_doc("Sourcing Run", sourcing_run.start())
				on = frappe.get_doc("Sourcing Run", sourcing_run.start(products=1, check_amazon="1"))
			finally:
				for p in patches:
					p.stop()
		self.assertEqual((off.check_amazon, on.check_amazon), (0, 1))
		self.assertEqual(seen, [0] * 6 + [1] * 6)

	def test_queue_passes_it_through(self):
		now = datetime(2026, 12, 2, 9, 0)
		for sent, passed in ((None, 0), ("0", 0), ("1", 1), (True, 1), (False, 0), ("false", 0)):
			with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=now):
				sourcing_run.queue(3, "Administrator", sent)
			self.assertEqual(enqueue.call_args.kwargs["check_amazon"], passed)

	def test_latest_reports_how_the_run_ran(self):
		with patch("frappe.sendmail"), patch("sales_engine.sourcing.pull.run"):
			for step in ("gates", "match", "demand", "price", "rank"):
				patch(f"sales_engine.sourcing.{step}.run").start()
			try:
				sourcing_run.start(products=1, check_amazon=1)
			finally:
				patch.stopall()
		self.assertEqual(sourcing_run.latest()["check_amazon"], 1)
