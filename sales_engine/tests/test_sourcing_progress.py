from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import demand, match, rank
from sales_engine.sourcing import run as sourcing_run
from sales_engine.sourcing.common import each
from sales_engine.tests.sourcing_fixtures import (
	CUSTOMER,
	FakeBuyerApi,
	agent_scores_everything,
	gated,
	new_run,
	no_commit,
	patched_api,
	product,
	set_single,
	set_up_store,
	variant,
)
from sales_engine.tests.test_sourcing_demand import keepa_product
from sales_engine.tests.test_sourcing_match import BALL, BUY_BOX, CHOSEN, FAMILY, P61, RESULTS, pairs


def candidate_at(offer_id, status, title="Auto-rotating cat ball", **values):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": status,
		"product_data": frappe.as_json(product(offer_id, [variant(f"{offer_id}-1", "Red")], title=title)),
		"variant_count": 1,
		"variants": [{"variant_id": f"{offer_id}-1", "passed": 1, **values}],
	}).insert(ignore_permissions=True)


def stored(run):
	row = frappe.db.get_value("Sourcing Run", run.name, ["current_step", "current_product", "progress", "summary"], as_dict=True)
	row.progress = frappe.parse_json(row.progress or "{}")
	row.summary = frappe.parse_json(row.summary or "{}")
	return row


class TestSourcingProgress(IntegrationTestCase):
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
		for doctype in ("Sales Engine Settings", "Supplier Catalogue API Settings", "Sourcing Gates", "Keepa Connector Settings"):
			frappe.clear_document_cache(doctype, doctype)

	def test_each_saves_progress_and_the_product_with_each_candidates_commit(self):
		long_title = "A very long supplier title that goes on and on well past sixty characters"
		names = [candidate_at(f"810{n}", "Pulled", title=long_title).name for n in range(1, 4)]
		run = new_run()
		seen = []

		def work(candidate):
			row = stored(run)
			seen.append((row.progress["gates"]["done"], row.progress["gates"]["total"], row.current_product))
			candidate.status = "Shortlisted"

		committed = []

		def commit():
			row = stored(run)
			if "gates" in row.progress:
				shortlisted = frappe.db.count("Sourcing Candidate", {"name": ["in", names], "status": "Shortlisted"})
				committed.append((row.progress["gates"]["done"], shortlisted))

		self.no_commit.stop()
		try:
			with patch("frappe.db.commit", side_effect=commit):
				each(run, "gates", work)
		finally:
			self.no_commit.start()
		self.assertEqual(seen, [(n, 3, f"810{n + 1} {long_title[:60]} (1 variant)") for n in range(3)])
		self.assertTrue(all(done == shortlisted for done, shortlisted in committed))
		self.assertEqual(committed[-1], (3, 3))
		self.assertEqual(stored(run).summary["gates"]["shortlisted"], 3)

	def test_a_step_that_fails_a_variant_updates_the_passing_variants_on_save(self):
		name = candidate_at("8140", "Pulled").name
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", name, "passing_variants"), 1)

		def work(candidate):
			candidate.variants[0].passed = 0
			candidate.status = "Shortlisted"

		each(new_run(), "gates", work)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", name, "passing_variants"), 0)

	def test_a_candidate_whose_work_fails_is_rolled_back_and_still_counted_done(self):
		names = [candidate_at(f"815{n}", "Pulled").name for n in range(1, 3)]
		run = new_run()

		def work(candidate):
			candidate.category = "half-done"
			candidate.save(ignore_permissions=True)
			if candidate.offer_id == "8151":
				raise RuntimeError("broke halfway")
			candidate.status = "Shortlisted"

		committed = []

		def commit():
			row = stored(run)
			if "gates" in row.progress:
				finished = frappe.db.count("Sourcing Candidate", {"name": ["in", names], "status": ["in", ["Shortlisted", "Stopped"]]})
				committed.append((row.progress["gates"]["done"], finished))

		self.no_commit.stop()
		try:
			with patch("frappe.db.commit", side_effect=commit):
				each(run, "gates", work)
		finally:
			self.no_commit.start()
		self.assertTrue(all(done == finished for done, finished in committed))
		self.assertEqual(committed[-1], (2, 2))
		broken = frappe.db.get_value("Sourcing Candidate", names[0], ["status", "retry", "category"], as_dict=True)
		self.assertEqual((broken.status, broken.retry, broken.category), ("Stopped", 1, None))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", names[1], "status"), "Shortlisted")
		self.assertEqual({key: stored(run).summary["gates"][key] for key in ("stopped", "shortlisted")}, {"stopped": 1, "shortlisted": 1})

	def test_a_dead_run_closes_its_open_step_and_its_timer_stops(self):
		stale = frappe.get_doc({
			"doctype": "Sourcing Run",
			"status": "Running",
			"started": datetime(2026, 11, 20, 1),
			"summary": "{}",
			"current_step": "match",
			"progress": frappe.as_json({"match": {"total": 4, "done": 1, "started": "2026-11-20 01:00:00", "finished": None, "seconds": None}}),
		}).insert(ignore_permissions=True)
		with patch("frappe.sendmail"), patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 20, 6)):
			sourcing_run.fail_dead_runs()
		progress = stored(stale).progress["match"]
		self.assertEqual((progress["finished"], progress["seconds"]), ("2026-11-20 06:00:00", 18000))
		with patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 21, 6)):
			self.assertEqual(sourcing_run.latest()["progress"]["match"]["seconds"], 18000)

	def test_the_run_names_its_step_while_it_runs_and_clears_it_after(self):
		seen = {}

		def pull_step(run):
			seen["pull"] = stored(run)

		def gates_step(run):
			seen["gates"] = stored(run)

		with patch("sales_engine.sourcing.pull.run", side_effect=pull_step), patch("sales_engine.sourcing.gates.run", side_effect=gates_step), patch("sales_engine.sourcing.match.run"), patch("sales_engine.sourcing.demand.run"), patch("sales_engine.sourcing.price.run"), patch("frappe.sendmail"):
			done = stored(frappe.get_doc("Sourcing Run", sourcing_run.start()))
		self.assertEqual(seen["pull"].current_step, "pull")
		self.assertTrue(seen["pull"].progress["pull"]["started"])
		self.assertIsNone(seen["pull"].progress["pull"]["finished"])
		self.assertEqual(seen["gates"].current_step, "gates")
		self.assertTrue(seen["gates"].progress["pull"]["finished"])
		self.assertEqual((done.current_step, done.current_product), (None, None))
		self.assertEqual(sorted(done.progress), sorted(sourcing_run.STEP_NAMES))
		for step in sourcing_run.STEP_NAMES:
			self.assertTrue(done.progress[step]["started"])
			self.assertTrue(done.progress[step]["finished"])
			self.assertGreaterEqual(done.progress[step]["seconds"], 0)

	def test_pull_counts_the_products_added_against_the_products_asked(self):
		items = [product(f"820{n}", [variant(f"820{n}-1", "Red")]) for n in range(1, 4)]
		run = frappe.get_doc({"doctype": "Sourcing Run", "status": "Running", "started": frappe.utils.now_datetime(), "summary": "{}", "products_asked": 2}).insert(ignore_permissions=True)
		from sales_engine.sourcing import pull

		with patched_api(FakeBuyerApi(items)):
			pull.run(run)
		progress = stored(run).progress["pull"]
		self.assertEqual((progress["total"], progress["done"]), (2, 2))
		self.assertEqual(stored(run).current_product, "8202 Auto-rotating cat ball (1 variant)")

	def test_match_records_its_planned_searches_before_searching_and_counts_its_paid_calls(self):
		gated(BALL)
		run = new_run()
		planned = []

		def search(url):
			planned.append(stored(run).progress["match"]["planned_searches"])
			return list({P61: RESULTS}.get(url, []))

		with (
			patch("sales_engine.sourcing.lens.search", side_effect=search),
			patch("sales_engine.sourcing.amazon.family", return_value=FAMILY),
			patch("sales_engine.sourcing.amazon.buy_box", return_value=BUY_BOX),
			patch("sales_engine.sourcing.amazon.offer_counts", return_value={}),
			patch("sales_engine.sourcing.amazon.read_items", return_value=[]),
			patch("sales_engine.sourcing.claude.ask", side_effect=[CHOSEN, pairs(("61", "B0RED"))]),
		):
			match.run(run)
		self.assertEqual(planned, [4, 4, 4, 4])
		row = stored(run)
		self.assertEqual({key: row.summary["match"][key] for key in ("lens_searches", "claude_calls", "buy_box_reads")}, {"lens_searches": 4, "claude_calls": 2, "buy_box_reads": 1})
		self.assertEqual((row.progress["match"]["total"], row.progress["match"]["done"]), (1, 1))

	def test_a_candidate_the_pre_scan_cannot_read_is_left_to_each(self):
		unreadable = frappe.get_doc({
			"doctype": "Sourcing Candidate",
			"customer": CUSTOMER,
			"offer_id": "8160",
			"status": "Shortlisted",
			"product_data": frappe.as_json(product("8160", [variant("8160-1", "Red")])),
			"variants": [{"variant_id": "no-such-variant", "passed": 1}],
		}).insert(ignore_permissions=True)
		ball = gated(BALL)
		run = new_run()
		with (
			patch("sales_engine.sourcing.lens.search", side_effect=lambda url: list({P61: RESULTS}.get(url, []))),
			patch("sales_engine.sourcing.amazon.family", return_value=FAMILY),
			patch("sales_engine.sourcing.amazon.buy_box", return_value=BUY_BOX),
			patch("sales_engine.sourcing.amazon.offer_counts", return_value={}),
			patch("sales_engine.sourcing.amazon.read_items", return_value=[]),
			patch("sales_engine.sourcing.claude.ask", side_effect=[CHOSEN, pairs(("61", "B0RED"))]),
		):
			match.run(run)
		self.assertEqual(stored(run).progress["match"]["planned_searches"], 4)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", unreadable.name, ["status", "stopped_step", "retry"]), ("Stopped", "match", 1))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", ball.name, "status"), "Matched")

	def test_demand_counts_its_keepa_calls(self):
		set_single("Keepa Connector Settings", {"keepa_default_domain": 10})
		candidate_at("8301", "Matched", asin="B0A")
		run = new_run()
		with patch("sales_engine.sourcing.demand.get_products", return_value={"B0A": keepa_product()}):
			demand.run(run)
		row = stored(run)
		self.assertEqual(row.summary["demand"]["keepa_calls"], 1)
		self.assertEqual((row.progress["demand"]["total"], row.progress["demand"]["done"]), (1, 1))

	def test_rank_counts_each_agent_call_and_its_progress(self):
		candidate_at("8401", "Priced", asp=800, monthly_sold=300)
		candidate_at("8402", "Priced", asp=800, monthly_sold=200)
		set_single("Sales Engine Settings", {"rank_batch_size": 1})
		run = new_run()
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=agent_scores_everything), patch("frappe.enqueue"):
			rank.run(run)
		row = stored(run)
		self.assertEqual(row.summary["rank"]["claude_calls"], 2)
		self.assertNotIn("agent calls", row.summary["rank"])
		self.assertEqual((row.progress["rank"]["total"], row.progress["rank"]["done"]), (2, 2))

	def test_latest_reports_the_progress_and_paid_calls(self):
		run = new_run()
		run.update({
			"current_step": "match",
			"current_product": "8501 Cat ball",
			"progress": frappe.as_json({"pull": {"total": 5, "done": 5, "started": "2026-12-02 10:00:00", "finished": "2026-12-02 10:00:12", "seconds": 12}, "match": {"total": 4, "done": 1, "started": "2026-12-02 10:00:20", "finished": None, "seconds": None, "planned_searches": 40}}),
			"summary": frappe.as_json({"pull": {"added": 5}, "match": {"lens_searches": 9, "claude_calls": 7, "matched": 1}, "demand": {"stopped": "not set: max_bsr"}}),
		})
		run.save(ignore_permissions=True)
		with patch("sales_engine.sourcing.run.now_datetime", return_value=frappe.utils.get_datetime("2026-12-02 10:11:22")):
			latest = sourcing_run.latest()
		self.assertEqual((latest["current_step"], latest["current_product"]), ("match", "8501 Cat ball"))
		self.assertEqual(latest["progress"]["pull"]["seconds"], 12)
		self.assertEqual(latest["progress"]["match"]["seconds"], 662)
		self.assertEqual(latest["progress"]["match"]["planned_searches"], 40)
		self.assertEqual(latest["counts"], {"pull": {"added": 5}, "match": {"lens_searches": 9, "claude_calls": 7, "matched": 1}, "demand": {}})
