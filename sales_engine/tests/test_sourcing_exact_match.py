from datetime import datetime
from unittest.mock import MagicMock, patch

import frappe
from alaiy_os_commerce.patches.v0 import nayaglobal_price_lists
from alaiy_os_commerce.tests.utils import pin_exchange_rate
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import demand, match, price, rank
from sales_engine.sourcing import run as sourcing_run
from sales_engine.tests.sourcing_fixtures import gated, new_run, no_commit, product, set_single, set_up_store, variant


def priced_variant(variant_id, colour):
	row = variant(variant_id, colour, weight=0.08, size=(5, 5, 5))
	row["price"] = {"amount": 1.00, "currency": "usd"}
	return row


BALL = product("7101", [priced_variant("71", "Red"), priced_variant("72", "Blue")])


def hit(asin, bsr, sold=300, title=None):
	current = [-1] * 19
	current[3], current[11], current[16], current[17] = bsr, 4, 45, 1200
	return {"asin": asin, "title": title or f"Cat ball {asin}", "monthlySold": sold, "stats": {"current": current}}


HITS = [hit("B0LOW", 1200, title="Cat toy kit with ball"), hit("B0SAME", 9800), hit("B0FAR", 30000)]
KINDS = {"results": [{"asin": "B0LOW", "same_kind": False, "why": "a kit"}, {"asin": "B0SAME", "same_kind": True, "why": "same ball"}, {"asin": "B0FAR", "same_kind": True, "why": "same ball"}]}


class TestSourcingExactMatch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		nayaglobal_price_lists.execute()
		pin_exchange_rate("USD", "INR", 80)
		pin_exchange_rate("INR", "CNY", 0.1)
		set_single("Keepa Connector Settings", {"keepa_default_domain": 10})
		self.keepa_key = patch("sales_engine.sourcing.demand.keepa_key", return_value="k")
		self.keepa_key.start()
		self.candidate = gated(BALL)
		frappe.db.delete("Sourcing Run")

	def tearDown(self):
		self.keepa_key.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		for doctype in ("Sales Engine Settings", "Supplier Catalogue API Settings", "Sourcing Gates", "Keepa Connector Settings"):
			frappe.clear_document_cache(doctype, doctype)

	def match_off(self):
		set_single("Sales Engine Settings", {"lens_country": "", "match_max_images": 0})
		run = new_run(exact_match=0)
		with (
			patch("sales_engine.sourcing.lens.search") as lens,
			patch("sales_engine.sourcing.amazon.buy_box") as buy_box,
			patch("sales_engine.sourcing.claude.ask") as ask,
		):
			match.run(run)
		for call in (lens, buy_box, ask):
			call.assert_not_called()
		return run

	def rewind(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, {"status": "Matched", "stop_reason": None, "retry": 0})
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name}, "passed", 1)

	def keyword(self, run, replies=None, hits=HITS, term="cat ball toy"):
		replies = replies or [{"term": term}, KINDS]
		client = MagicMock()
		client.return_value.search_products.return_value = {"products": hits}
		with patch("sales_engine.sourcing.demand.KeepaClient", client), patch("sales_engine.sourcing.claude.ask", side_effect=list(replies)) as ask:
			demand.run(run)
		self.client, self.ask = client.return_value, ask
		self.candidate.reload()

	def test_skipping_clears_old_exact_match_fields(self):
		first = self.candidate.variants[0]
		first.update({"asin": "B0OLD", "similar_asin": "B0OLD", "lane": "proven", "buy_box": 500})
		self.candidate.last_run = None
		self.candidate.save(ignore_permissions=True)
		self.match_off()
		self.candidate.reload()
		row = self.candidate.variants[0]
		self.assertEqual((row.asin, row.similar_asin, row.lane, row.buy_box), (None, None, None, 0))

	def test_skipping_with_no_passing_variant_stops_the_candidate(self):
		for row in self.candidate.variants:
			row.passed = 0
		self.candidate.last_run = None
		self.candidate.save(ignore_permissions=True)
		self.match_off()
		self.candidate.reload()
		self.assertEqual((self.candidate.status, self.candidate.stop_reason), ("Stopped", "no variant passed to the match step"))

	def test_match_off_skips_to_matched_as_a_new_listing(self):
		run = self.match_off()
		self.candidate.reload()
		self.assertEqual((self.candidate.status, self.candidate.new_listing), ("Matched", 1))
		self.assertTrue(all(row.new_listing for row in self.candidate.variants))
		checks = [(c.variant_id, c.result, c.reason) for c in self.candidate.checks if c.step == "match"]
		self.assertEqual(checks, [(v["id"], "pass", "skipped: exact match off; new listing under the retailer's brand") for v in BALL["variants"]])
		self.assertEqual(frappe.parse_json(run.progress)["match"]["skipped"], "exact match off")

	def test_keyword_demand_uses_the_lowest_bsr_same_kind_result(self):
		run = self.match_off()
		self.keyword(run)
		self.assertEqual(self.candidate.status, "Demand checked")
		for row in self.candidate.variants:
			self.assertEqual((row.similar_asin, row.lane, row.bsr, row.monthly_sold, row.new_listing), ("B0SAME", "new", 9800, 300, 1))
		reasons = {c.reason for c in self.candidate.checks if c.step == "demand"}
		self.assertEqual(reasons, {"keyword 'cat ball toy': similar item B0SAME: 300 sold a month, BSR 9800, new"})
		evidence = frappe.parse_json(self.candidate.demand_search)
		self.assertEqual(evidence["term"], "cat ball toy")
		self.assertEqual([(r["asin"], r["bsr"], r["same_kind"], r["why"]) for r in evidence["results"]][:2], [("B0LOW", 1200, False, "a kit"), ("B0SAME", 9800, True, "same ball")])
		counts = frappe.parse_json(run.summary)["demand"]
		self.assertEqual((counts["keepa_calls"], counts["claude_calls"]), (1, 2))
		self.assertEqual(self.client.search_products.call_args.args, ("cat ball toy",))
		self.assertEqual(self.client.search_products.call_args.kwargs, {"domain": 10, "asins_only": False, "stats": 90, "rating": True})
		self.assertEqual(run.keepa_asins, 3)

	def test_an_off_run_candidate_goes_through_price_and_rank(self):
		run = self.match_off()
		self.keyword(run)
		price.run(run)
		self.candidate.reload()
		self.assertEqual((self.candidate.status, self.candidate.stop_reason), ("Priced", None))
		self.assertTrue(all(row.passed and not row.buy_box and row.asp for row in self.candidate.variants))
		facts = rank.facts(self.candidate)
		self.assertEqual([v["listing"] for v in facts["passing_variants"]], ["new listing"] * 2)

	def test_too_few_same_kind_results_stop_the_product(self):
		run = self.match_off()
		set_single("Sourcing Gates", {"demand_min_same_kind": 3})
		self.keyword(run)
		self.assertEqual((self.candidate.status, self.candidate.retry), ("Stopped", 1))
		self.assertEqual(self.candidate.stop_reason, "not enough data: 2 same-kind results with a BSR for 'cat ball toy', need 3")

	def test_a_bad_term_reply_stops_with_retry(self):
		run = self.match_off()
		self.keyword(run, replies=[{"term": " "}])
		self.assertEqual((self.candidate.status, self.candidate.retry), ("Stopped", 1))
		self.assertIn("reply rejected", self.candidate.stop_reason)

	def test_a_bad_same_kind_reply_stops_with_retry(self):
		run = self.match_off()
		self.keyword(run, replies=[{"term": "cat ball toy"}, {"results": [{"asin": "B0SAME", "same_kind": "yes"}]}])
		self.assertEqual((self.candidate.status, self.candidate.retry), ("Stopped", 1))
		self.assertIn("reply rejected", self.candidate.stop_reason)

	def test_settings_change_what_is_sent(self):
		run = self.match_off()
		set_single("Sourcing Gates", {"demand_search_results": 2, "demand_stats_days": 30, "demand_term_min_words": 3, "demand_term_max_words": 7})
		self.keyword(run)
		self.assertEqual(self.client.search_products.call_args.kwargs["stats"], 30)
		self.assertIn("3 to 7 words", self.ask.call_args_list[0].args[0])
		sent = frappe.parse_json(self.ask.call_args_list[1].args[1].removeprefix("<data>").removesuffix("</data>"))
		self.assertEqual([r["asin"] for r in sent["results"]], ["B0LOW", "B0SAME"])
		self.assertEqual(self.ask.call_args_list[0].kwargs, {"model_field": "demand_model", "tokens_field": "demand_max_tokens"})

	def test_a_same_kind_reply_that_omits_or_repeats_an_asin_is_rejected(self):
		for results in (KINDS["results"][:2], KINDS["results"] + KINDS["results"][:1]):
			self.rewind()
			run = new_run(exact_match=0)
			self.keyword(run, replies=[{"term": "cat ball toy"}, {"results": results}])
			self.assertEqual((self.candidate.status, self.candidate.retry), ("Stopped", 1))
			self.assertIn("reply rejected", self.candidate.stop_reason)
			self.assertIsNone(self.candidate.demand_search)

	def test_a_search_with_no_products_stops_with_not_enough_data(self):
		run = self.match_off()
		self.keyword(run, replies=[{"term": "cat ball toy"}], hits=[])
		self.assertEqual((self.candidate.status, self.candidate.retry), ("Stopped", 1))
		self.assertEqual(self.candidate.stop_reason, "not enough data: 0 same-kind results with a BSR for 'cat ball toy', need 1")
		self.assertEqual(frappe.parse_json(self.candidate.demand_search), {"term": "cat ball toy", "results": []})

	def test_a_retry_searches_again(self):
		run = self.match_off()
		self.keyword(run, replies=[{"term": "cat ball toy"}], hits=[])
		self.rewind()
		self.keyword(new_run(exact_match=0), replies=[KINDS], hits=HITS)
		self.assertEqual(self.candidate.status, "Demand checked")

	def test_a_missing_keepa_key_stops_the_step_once(self):
		run = self.match_off()
		with patch("sales_engine.sourcing.demand.keepa_key", return_value=None), patch("sales_engine.sourcing.demand.KeepaClient") as keepa, self.assertRaises(demand.NotSet) as raised:
			demand.run(run)
		self.assertEqual(str(raised.exception), "not set: Keepa API key")
		keepa.assert_not_called()

	def test_keyword_demand_needs_its_settings(self):
		run = self.match_off()
		set_single("Sourcing Gates", {"demand_search_results": 0})
		with patch("sales_engine.sourcing.demand.KeepaClient"), self.assertRaises(demand.NotSet):
			demand.run(run)

	def test_keepa_must_read_amazon_in_in_every_run(self):
		run = self.match_off()
		set_single("Keepa Connector Settings", {"keepa_default_domain": 1})
		with patch("sales_engine.sourcing.demand.KeepaClient") as keepa, self.assertRaises(demand.NotSet):
			demand.run(run)
		keepa.assert_not_called()

	def test_start_defaults_off_and_one_turns_it_on(self):
		steps = ("pull", "gates", "match", "demand", "price", "rank")
		seen = []
		patches = [patch(f"sales_engine.sourcing.{step}.run", side_effect=lambda run: seen.append(run.exact_match)) for step in steps]
		with patch("frappe.sendmail"):
			for p in patches:
				p.start()
			try:
				off = frappe.get_doc("Sourcing Run", sourcing_run.start())
				on = frappe.get_doc("Sourcing Run", sourcing_run.start(products=1, exact_match="1"))
			finally:
				for p in patches:
					p.stop()
		self.assertEqual((off.exact_match, on.exact_match), (0, 1))
		self.assertEqual(seen, [0] * 6 + [1] * 6)

	def test_queue_passes_it_through(self):
		now = datetime(2026, 12, 2, 9, 0)
		for sent, passed in ((None, 0), ("0", 0), ("1", 1), (True, 1), (False, 0), ("false", 0)):
			with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=now):
				sourcing_run.queue(3, "Administrator", sent)
			self.assertEqual(enqueue.call_args.kwargs["exact_match"], passed)

	def test_latest_reports_how_the_run_ran(self):
		patches = [patch(f"sales_engine.sourcing.{step}.run") for step in ("pull", "gates", "match", "demand", "price", "rank")]
		with patch("frappe.sendmail"):
			for p in patches:
				p.start()
			try:
				sourcing_run.start(products=1, exact_match=1)
			finally:
				for p in patches:
					p.stop()
		self.assertEqual(sourcing_run.latest()["exact_match"], 1)
