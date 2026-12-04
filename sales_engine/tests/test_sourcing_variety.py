import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from sales_engine.sourcing import pull, rank
from sales_engine.sourcing import run as sourcing_run
from sales_engine.tests.sourcing_fixtures import (
	CATEGORY,
	CUSTOMER,
	FakeBuyerApi,
	new_run,
	no_commit,
	patched_api,
	product,
	set_single,
	set_up_store,
	variant,
)
from sales_engine.tests.test_sourcing_manual_run import KITCHEN, Shelves, pulled_ids, run_with, two_categories
from sales_engine.tests.test_sourcing_rank import priced, reply, state

SHELF = [product(f"61{n}", [variant(f"61{n}-1", "Red")]) for n in range(1, 4)]


def finish(run):
	run.db_set("status", "Done")


def backdate(name, days):
	frappe.db.sql("update `tabSourcing Candidate` set modified=%s where name=%s", (add_days(now_datetime(), -days), name))


def stuck(offer_id, step="demand"):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": "Stopped",
		"stopped_step": step,
		"stop_reason": "not enough data: BSR",
		"retry": 1,
		"product_data": frappe.as_json(product(offer_id, [variant(f"{offer_id}-1", "Red")])),
		"variants": [{"variant_id": f"{offer_id}-1", "passed": 0}],
		"checks": [{"step": step, "check": "Demand", "variant_id": f"{offer_id}-1", "result": "not enough data", "reason": "not enough data: BSR"}],
	}).insert(ignore_permissions=True)


class VarietyCase(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		frappe.db.delete("Sourcing Run")
		frappe.db.delete("Sourcing Candidate", {"customer": CUSTOMER})

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")


class TestPullRotatesCategories(VarietyCase):
	def test_a_manual_run_starts_its_turn_on_the_next_category_each_run(self):
		two_categories()
		with patched_api(Shelves({CATEGORY: SHELF, KITCHEN: [product("621", [variant("621-1", "Red")])]})):
			run = run_with(1)
			pull.run(run)
			finish(run)
			self.assertEqual(pulled_ids(), ["611"])
			run = run_with(1)
			pull.run(run)
		self.assertEqual(pulled_ids(), ["611", "621"])


class TestRetryRecheckWindow(VarietyCase):
	def retry(self):
		run = new_run()
		sourcing_run.retry_stopped(run)
		return run

	def test_a_product_stopped_recently_is_not_checked_again(self):
		set_single("Sales Engine Settings", {"recheck_after_days": 7})
		recent, old = stuck("631"), stuck("632")
		backdate(old.name, 8)
		run = self.retry()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", recent.name, ["status", "retry"]), ("Stopped", 1))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", old.name, ["status", "retry"]), ("Matched", 0))
		self.assertEqual(frappe.parse_json(run.progress)["retry"]["total"], 1)

	def test_zero_days_checks_stopped_products_on_every_run(self):
		set_single("Sales Engine Settings", {"recheck_after_days": 0})
		recent = stuck("633")
		self.retry()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", recent.name, "status"), "Matched")

	def test_one_product_that_fails_its_retry_does_not_stop_the_others(self):
		broken, fine = stuck("635", step="gates"), stuck("636")
		with patched_api(FakeBuyerApi([])):
			run = self.retry()
		self.assertIn("retry: product 635", run.errors)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", broken.name, ["status", "retry"]), ("Stopped", 1))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", fine.name, "status"), "Matched")
		self.assertEqual(frappe.parse_json(run.summary)["retry"], {"error": 1, "retried": 1})
		self.assertEqual(frappe.parse_json(run.progress)["retry"]["done"], 2)

	def test_a_retry_whose_last_run_was_deleted_still_saves(self):
		candidate = stuck("637")
		earlier = new_run()
		frappe.db.set_value("Sourcing Candidate", candidate.name, "last_run", earlier.name)
		frappe.db.delete("Sourcing Run", {"name": earlier.name})
		run = self.retry()
		self.assertFalse(run.errors)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, ["status", "last_run"]), ("Matched", run.name))


class TestRunStatus(VarietyCase):
	def start(self, **patches):
		steps = {step: patch(f"sales_engine.sourcing.{step}.run", **patches.get(step, {})) for step in ("pull", "gates", "match", "demand", "price", "rank")}
		with patch("frappe.sendmail") as sendmail:
			for step in steps.values():
				step.start()
			try:
				name = sourcing_run.start(products=5)
			finally:
				for step in steps.values():
					step.stop()
		return frappe.get_doc("Sourcing Run", name), sendmail

	def test_a_product_error_is_noted_but_the_run_is_done(self):
		def gates(run):
			run.errors = "gates: product 701: Traceback ...\n"

		run, sendmail = self.start(gates={"side_effect": gates})
		self.assertEqual(run.status, "Done")
		self.assertIn("gates: product 701", run.errors)
		sendmail.assert_called_once()

	def test_a_step_that_breaks_fails_the_run(self):
		run, _sendmail = self.start(match={"side_effect": RuntimeError("Lens is down")})
		self.assertEqual(run.status, "Failed")
		self.assertIn("match: Traceback", run.errors)


class TestRankShowsNewProducts(VarietyCase):
	def setUp(self):
		super().setUp()
		set_single("Sales Engine Settings", {"shown_per_night": 2, "rank_batch_size": 20})

	def test_a_product_scored_earlier_is_not_sent_to_the_agent_again(self):
		earlier = priced("6401", 800)
		frappe.db.set_value("Sourcing Candidate", earlier.name, {"agent_score": 95, "ranked_on": add_days(now_datetime(), -1)})
		fresh = priced("6402", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((fresh, 60))) as ask:
			rank.run(new_run())
		self.assertEqual(ask.call_count, 1)
		self.assertNotIn(earlier.name, ask.call_args.args[0])
		self.assertEqual(state(earlier), ("Shown", 1, 95))
		self.assertEqual(state(fresh), ("Shown", 2, 60))

	def test_a_product_scored_before_reshow_days_is_scored_again(self):
		stale = priced("6404", 800)
		frappe.db.set_value("Sourcing Candidate", stale.name, {"agent_score": 95, "ranked_on": add_days(now_datetime(), -31)})
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((stale, 40))) as ask:
			rank.run(new_run())
		self.assertEqual(ask.call_count, 1)
		self.assertIn(stale.name, ask.call_args.args[0])
		self.assertEqual(state(stale), ("Shown", 1, 40))
		self.assertGreater(frappe.db.get_value("Sourcing Candidate", stale.name, "ranked_on"), add_days(now_datetime(), -1))

	def test_nothing_new_to_score_asks_the_agent_nothing(self):
		earlier = priced("6403", 800)
		frappe.db.set_value("Sourcing Candidate", earlier.name, {"agent_score": 70, "ranked_on": add_days(now_datetime(), -1)})
		with patch("sales_engine.sourcing.rank.ask_agent") as ask:
			rank.run(new_run())
		ask.assert_not_called()
		self.assertEqual(state(earlier), ("Shown", 1, 70))

	def test_a_product_shown_recently_gives_its_place_to_new_ones(self):
		yesterday = priced("6411", 800, status="Shown")
		frappe.db.set_value("Sourcing Candidate", yesterday.name, {"agent_score": 99, "ranked_on": add_days(now_datetime(), -1), "shown_on": add_days(now_datetime(), -1)})
		first, second = priced("6412", 800), priced("6413", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((first, 50), (second, 40))):
			rank.run(new_run())
		self.assertEqual(state(yesterday), ("Priced", 0, 99))
		self.assertEqual(state(first), ("Shown", 1, 50))
		self.assertEqual(state(second), ("Shown", 2, 40))
		self.assertTrue(frappe.db.get_value("Sourcing Candidate", first.name, "shown_on"))

	def test_after_reshow_days_a_product_may_be_shown_again(self):
		long_ago = priced("6421", 800)
		frappe.db.set_value("Sourcing Candidate", long_ago.name, {"agent_score": 99, "ranked_on": add_days(now_datetime(), -1), "shown_on": add_days(now_datetime(), -31)})
		with patch("sales_engine.sourcing.rank.ask_agent") as ask:
			rank.run(new_run())
		ask.assert_not_called()
		self.assertEqual(state(long_ago), ("Shown", 1, 99))

	def test_a_bad_reply_loses_only_its_batch(self):
		set_single("Sales Engine Settings", {"rank_batch_size": 1})
		first, second = priced("6431", 800), priced("6432", 800)
		bad = json.dumps({"ranked": []})
		run = new_run()
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=[bad, bad, reply((second, 70))]) as ask:
			rank.run(run)
		self.assertEqual(ask.call_count, 3)
		self.assertEqual(state(first), ("Priced", 0, 0))
		self.assertFalse(frappe.db.get_value("Sourcing Candidate", first.name, "ranked_on"))
		self.assertEqual(state(second), ("Shown", 1, 70))
		self.assertIn("rank: a batch was not scored and waits for the next run", run.errors)
		self.assertFalse(run.flags.step_failed)

	def test_when_no_batch_is_scored_the_rank_step_fails(self):
		set_single("Sales Engine Settings", {"rank_batch_size": 1})
		priced("6441", 800), priced("6442", 800)
		run = new_run()
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=RuntimeError("Anthropic is down")):
			rank.run(run)
		self.assertIn("rank: nothing shown tonight", run.errors)
		self.assertTrue(run.flags.step_failed)
