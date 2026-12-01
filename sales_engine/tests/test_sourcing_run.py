from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import rank
from sales_engine.sourcing import run as nightly_run
from sales_engine.tests.sourcing_fixtures import (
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
from sales_engine.tests.test_sourcing_demand import keepa_product
from sales_engine.tests.test_sourcing_match import CHOSEN, FAMILY, found, judge, pairs
from sales_engine.tests.test_sourcing_records import make_user


def priced(offer_id, monthly_sold):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": "Priced",
		"variants": [{"variant_id": f"{offer_id}-1", "passed": 1, "monthly_sold": monthly_sold}],
	}).insert(ignore_permissions=True)


class TestSourcingRun(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		frappe.db.delete("Sourcing Run")

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_rank_shows_only_the_settings_count(self):
		set_single("Sales Engine Settings", {"shown_per_night": 2})
		low, top, middle = priced("4001", 100), priced("4002", 300), priced("4003", 200)
		rank.run(new_run())
		states = {doc.offer_id: (doc.status, doc.rank) for doc in (frappe.get_doc("Sourcing Candidate", d.name) for d in (low, top, middle))}
		self.assertEqual(states, {"4002": ("Shown", 1), "4003": ("Shown", 2), "4001": ("Priced", 0)})

	def test_rank_drafts_a_shown_new_listing_once(self):
		set_single("Sales Engine Settings", {"shown_per_night": 3})
		gap, joins, drafted = priced("4701", 300), priced("4702", 200), priced("4703", 100)
		frappe.db.set_value("Sourcing Candidate", gap.name, "new_listing", 1)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": gap.name}, "new_listing", 1)
		frappe.db.set_value("Sourcing Candidate", drafted.name, {"new_listing": 1, "listing_status": "Drafted"})
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": drafted.name}, "new_listing", 1)
		with patch("frappe.enqueue") as enqueue:
			rank.run(new_run())
		self.assertEqual([c.kwargs["candidate"] for c in enqueue.call_args_list], [gap.name])
		self.assertEqual(enqueue.call_args.args[0], "sales_engine.listing.draft.run")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", gap.name, ["status", "listing_status"]), ("Shown", "Drafting"))
		self.assertFalse(frappe.db.get_value("Sourcing Candidate", joins.name, "listing_status"))

	def test_rank_clears_a_new_listing_flag_whose_variants_were_dropped(self):
		stale = priced("4704", 300)
		stale.append("variants", {"variant_id": "4704-2", "passed": 0, "new_listing": 1})
		stale.new_listing = 1
		stale.save(ignore_permissions=True)
		with patch("frappe.enqueue") as enqueue:
			rank.run(new_run())
		enqueue.assert_not_called()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", stale.name, ["status", "new_listing"]), ("Shown", 0))
		self.assertFalse(frappe.db.get_value("Sourcing Candidate", stale.name, "listing_status"))

	def test_a_second_run_continues_without_redoing_work(self):
		item = product("4101", [variant("41", "Red"), variant("42", "Green")])
		match_patches = (
			patch("sales_engine.sourcing.lens.search", side_effect=lambda url: [found("B0RED", by=url)] if url.endswith("/41.jpg") else [found("B0GRN", by=url)] if url.endswith("/42.jpg") else []),
			patch("sales_engine.sourcing.amazon.family", return_value=FAMILY),
			patch("sales_engine.sourcing.amazon.buy_box", return_value={"B0RED": 693.0, "B0GRN": 649.0}),
			patch("sales_engine.sourcing.amazon.already_sold", return_value=False),
			patch("sales_engine.sourcing.claude.ask", side_effect=[CHOSEN, pairs(("41", "B0RED")), judge("B0GRN"), pairs(("42", "B0GRN"))]),
		)
		with patched_api(FakeBuyerApi([item])), match_patches[0], match_patches[1], match_patches[2], match_patches[3], match_patches[4]:
			with patch("sales_engine.sourcing.demand.get_products", side_effect=RuntimeError("Keepa down")):
				first = frappe.get_doc("Sourcing Run", nightly_run.start())
			self.assertEqual(first.status, "Failed")
			self.assertIn("Keepa down", first.errors)
			with patch("sales_engine.sourcing.demand.get_products", return_value={"B0RED": keepa_product(), "B0GRN": keepa_product()}) as keepa:
				nightly_run.start()
		keepa.assert_called_once_with(["B0RED", "B0GRN"])
		self.assertEqual(frappe.db.count("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "4101"}), 1)

	def test_an_empty_gate_stops_its_step_and_the_run_says_so(self):
		set_single("Sourcing Gates", {"max_bsr": None})
		waiting = priced("4201", 300)
		with patch("sales_engine.sourcing.pull.run"), patch("sales_engine.sourcing.gates.run"), patch("sales_engine.sourcing.match.run"), patch("sales_engine.sourcing.price.run"):
			done = frappe.get_doc("Sourcing Run", nightly_run.start())
		self.assertEqual(frappe.parse_json(done.summary)["demand"]["stopped"], "not set: max_bsr")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", waiting.name, "status"), "Shown")

	def test_not_enough_data_is_retried_next_run(self):
		candidate = frappe.get_doc({
			"doctype": "Sourcing Candidate",
			"customer": CUSTOMER,
			"offer_id": "4301",
			"status": "Stopped",
			"stopped_step": "demand",
			"retry": 1,
			"stop_reason": "4301-1: not enough data: BSR",
			"variants": [{"variant_id": "4301-1", "asin": "B0RED", "passed": 0}],
			"checks": [{"step": "demand", "check": "Demand", "variant_id": "4301-1", "result": "not enough data", "reason": "not enough data: BSR"}],
		}).insert(ignore_permissions=True)
		with patch("sales_engine.sourcing.pull.run"), patch("sales_engine.sourcing.gates.run"), patch("sales_engine.sourcing.match.run"), patch("sales_engine.sourcing.demand.run"), patch("sales_engine.sourcing.price.run"):
			nightly_run.start()
		candidate.reload()
		self.assertEqual((candidate.status, candidate.retry, candidate.variants[0].passed), ("Matched", 0, 1))
		self.assertEqual([row for row in candidate.checks if row.step == "demand"], [])

	def test_a_failed_run_emails_admin_and_system_manager(self):
		admin, manager = make_user("Admin"), make_user("System Manager")
		with patch("sales_engine.sourcing.pull.run", side_effect=RuntimeError("boom")), patch("frappe.sendmail") as sendmail:
			nightly_run.start()
		recipients = sendmail.call_args.kwargs["recipients"]
		self.assertIn(admin, recipients)
		self.assertIn(manager, recipients)
		self.assertIn("Failed", sendmail.call_args.kwargs["subject"])

	def test_nightly_waits_for_the_run_hour(self):
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 3)):
			nightly_run.nightly()
		enqueue.assert_not_called()
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 1)):
			nightly_run.nightly()
		enqueue.assert_called_once_with("sales_engine.sourcing.run.start", queue="long", timeout=14400)

	def test_a_run_left_running_on_an_earlier_day_is_failed_and_reported(self):
		stale = frappe.get_doc({"doctype": "Sourcing Run", "status": "Running", "started": datetime(2026, 11, 20, 1), "summary": "{}"}).insert(ignore_permissions=True)
		with patch("frappe.sendmail") as sendmail, patch("frappe.enqueue"), patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 3)):
			nightly_run.nightly()
		stale.reload()
		self.assertEqual(stale.status, "Failed")
		self.assertIn("never finished", stale.errors)
		sendmail.assert_called_once()

	def test_a_step_that_fails_after_a_commit_still_finishes_the_run(self):
		from alaiy_os_commerce.tests.utils import pin_exchange_rate

		from sales_engine.tests.sourcing_fixtures import gated, mariadb_commit

		pin_exchange_rate("USD", "INR", 80)

		good = gated(product("4401", [variant("44", "Red")]))
		bad = gated(product("4402", [variant("45", "Red")]))
		for candidate in (good, bad):
			candidate.status = "Demand checked"
			candidate.variants[0].update({"asin": "B0RED", "buy_box": 649})
			candidate.save(ignore_permissions=True)
		frappe.db.delete("Sourcing Run")
		for candidate, amount in ((good, 1.00), (bad, 2.00)):
			data = frappe.parse_json(candidate.product_data)
			data["variants"][0]["price"] = {"amount": amount, "currency": "usd"}
			frappe.db.set_value("Sourcing Candidate", candidate.name, "product_data", frappe.as_json(data))

		def price_values(price_list, cost, currency, weight, run_date=None):
			if cost == 2.00:
				raise ZeroDivisionError("a step broke")
			return {"price": 902, "saved": {"nlc": 407.8, "sv": 507.34, "svc": 577.34, "sva": 721.68, "asp": 902}}

		self.no_commit.stop()
		try:
			with (
				mariadb_commit(),
				patch("frappe.sendmail") as sendmail,
				patch("alaiy_os_commerce.pricing_engine.price_values", side_effect=price_values),
				patch("sales_engine.sourcing.pull.run"), patch("sales_engine.sourcing.gates.run"), patch("sales_engine.sourcing.match.run"), patch("sales_engine.sourcing.demand.run"),
			):
				done = frappe.get_doc("Sourcing Run", nightly_run.start())
		finally:
			self.no_commit.start()
		self.assertEqual(done.status, "Failed")
		self.assertIn("4402", done.errors)
		sendmail.assert_called_once()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", good.name, "status"), "Shown")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", bad.name, ["status", "retry"]), ("Stopped", 1))

	def test_a_gates_retry_reads_nayaglobal_again(self):
		from sales_engine.tests.sourcing_fixtures import gated

		stale = gated(product("4501", [variant("46", "Red", weight=None, size=None)]))
		self.assertEqual((stale.status, stale.stopped_step, stale.retry), ("Stopped", "gates", 1))
		frappe.db.set_value("Sourcing Run", {"status": "Running"}, "status", "Done")
		fixed = product("4501", [variant("46", "Red", weight=0.3)])
		with patched_api(FakeBuyerApi([fixed])), patch("sales_engine.sourcing.pull.run"), patch("sales_engine.sourcing.match.run"), patch("sales_engine.sourcing.demand.run"), patch("sales_engine.sourcing.price.run"):
			nightly_run.start()
		stale.reload()
		self.assertEqual(stale.status, "Shortlisted")
		self.assertEqual(frappe.parse_json(stale.product_data)["variants"][0]["weight_kg"], 0.3)

	def test_rank_uses_bsr_when_monthly_sold_is_missing(self):
		set_single("Sales Engine Settings", {"shown_per_night": 1})
		fast = priced("4602", 0)
		slow = priced("4601", 0)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": slow.name}, {"bsr": 40000, "missing": '["monthly_sold"]'})
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": fast.name}, {"bsr": 900, "missing": '["monthly_sold"]'})
		rank.run(new_run())
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", fast.name, "status"), "Shown")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", slow.name, "status"), "Priced")
