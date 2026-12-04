from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from sales_engine.sourcing import pull
from sales_engine.sourcing import run as sourcing_run
from sales_engine.tests.sourcing_fixtures import (
	CATEGORY,
	CUSTOMER,
	FakeBuyerApi,
	no_commit,
	ok,
	patched_api,
	product,
	set_single,
	set_up_store,
	variant,
)
from sales_engine.tests.test_sourcing_records import make_user

KITCHEN = "kitchen"
PETS = [product(f"51{n}", [variant(f"51{n}-1", "Red")]) for n in range(1, 4)]
POTS = [product(f"52{n}", [variant(f"52{n}-1", "Red")]) for n in range(1, 4)]


class Shelves(FakeBuyerApi):
	def __init__(self, shelves):
		super().__init__([item for items in shelves.values() for item in items], categories=list(shelves))
		self.shelves = shelves

	def __call__(self, method, url, headers=None, json=None, timeout=None):
		if url.endswith("/v1/products/list"):
			self.calls.append(("/v1/products/list", json))
			items = self.shelves[json["category_id"]]
			start = (json["page"] - 1) * 2
			page = [{"id": item["id"], "title": item["title"]} for item in items[start : start + 2]]
			return ok({"products": page, "page": {"page": json["page"], "page_size": 2, "has_more": start + 2 < len(items)}})
		return super().__call__(method, url, headers, json, timeout)


def two_categories():
	frappe.get_doc({"doctype": "Retailer Category", "parent": CUSTOMER, "parenttype": "Customer", "parentfield": "retailer_categories", "category": KITCHEN, "idx": 2}).db_insert()


def pulled_ids():
	return frappe.get_all("Sourcing Candidate", filters={"customer": CUSTOMER}, order_by="creation asc", pluck="offer_id")


def run_with(products_asked):
	return frappe.get_doc({"doctype": "Sourcing Run", "status": "Running", "started": frappe.utils.now_datetime(), "summary": "{}", "products_asked": products_asked}).insert(ignore_permissions=True)


class TestSourcingManualRun(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		two_categories()
		frappe.db.delete("Sourcing Run")
		frappe.db.delete("Sourcing Candidate", {"customer": CUSTOMER})

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_a_manual_run_pulls_the_total_in_turn_across_categories(self):
		with patched_api(Shelves({CATEGORY: PETS, KITCHEN: POTS})):
			pull.run(run_with(3))
		self.assertEqual(pulled_ids(), ["511", "521", "512"])
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", {"offer_id": "521"}, "category"), KITCHEN)

	def test_a_manual_run_with_no_chosen_category_shares_the_total_across_every_nayaglobal_category(self):
		frappe.db.delete("Retailer Category", {"parent": CUSTOMER})
		with patched_api(Shelves({CATEGORY: PETS, KITCHEN: POTS})):
			pull.run(run_with(3))
		self.assertEqual(pulled_ids(), ["511", "521", "512"])

	def test_a_manual_run_skips_products_that_are_already_candidates(self):
		frappe.get_doc({"doctype": "Sourcing Candidate", "customer": CUSTOMER, "offer_id": "511", "status": "Shown"}).insert(ignore_permissions=True)
		run = run_with(3)
		with patched_api(Shelves({CATEGORY: PETS, KITCHEN: POTS})):
			pull.run(run)
		self.assertEqual(pulled_ids(), ["511", "512", "521", "513"])
		self.assertEqual(frappe.parse_json(run.summary)["pull"], {"already a candidate": 1, "added": 3, "variants": 3, "most variants": 1})

	def test_a_manual_run_stops_when_every_category_runs_out(self):
		with patched_api(Shelves({CATEGORY: PETS[:1], KITCHEN: POTS[:2]})):
			pull.run(run_with(10))
		self.assertEqual(pulled_ids(), ["511", "521", "522"])

	def test_the_nightly_run_still_pulls_products_per_category_each(self):
		set_single("Sales Engine Settings", {"products_per_category": 2})
		api = Shelves({CATEGORY: PETS, KITCHEN: POTS})
		with patched_api(api):
			pull.run(run_with(0))
		self.assertEqual(pulled_ids(), ["511", "512", "521", "522"])
		self.assertEqual([body["page"] for path, body in api.calls if path == "/v1/products/list"], [1, 1])

	def test_start_records_who_asked_for_how_many(self):
		user = make_user("Admin")
		seen = []
		with (
			patch("sales_engine.sourcing.pull.run", side_effect=lambda run: seen.append(run.products_asked)),
			patch("sales_engine.sourcing.gates.run"), patch("sales_engine.sourcing.match.run"), patch("sales_engine.sourcing.demand.run"),
			patch("sales_engine.sourcing.price.run"), patch("sales_engine.sourcing.rank.run"), patch("frappe.sendmail"),
		):
			done = frappe.get_doc("Sourcing Run", sourcing_run.start(products="3", started_by=user))
			nightly = frappe.get_doc("Sourcing Run", sourcing_run.start())
		self.assertEqual(seen, [3, 0])
		self.assertEqual((done.products_asked, done.started_by, done.status), (3, user, "Done"))
		self.assertEqual((nightly.products_asked, nightly.started_by), (0, None))

	def test_start_now_queues_the_run_with_the_number(self):
		now = datetime(2026, 12, 1, 14, 3)
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=now):
			self.assertEqual(sourcing_run.start_now("5"), {"products": 5, "queued_at": now})
		enqueue.assert_called_once_with("sales_engine.sourcing.run.start", queue="long", timeout=14400, products=5, started_by="Administrator", exact_match=0, skip_retry=0)

	def test_a_number_outside_1_to_100_is_refused(self):
		with patch("frappe.enqueue") as enqueue:
			for products in (0, 101, "abc", "2.5", None):
				with self.assertRaises(frappe.ValidationError, msg=products):
					sourcing_run.start_now(products)
				self.assertEqual(frappe.parse_json(frappe.local.message_log[-1])["message"], "Pick between 1 and 100 products.")
			with self.assertRaises(frappe.ValidationError):
				sourcing_run.start(products=0)
		enqueue.assert_not_called()

	def test_a_run_already_running_refuses(self):
		run_with(0)
		with patch("frappe.enqueue") as enqueue:
			self.assertRaises(frappe.ValidationError, sourcing_run.start_now, 5)
			self.assertEqual(frappe.parse_json(frappe.local.message_log[-1])["message"], "A sourcing run is already running.")
			self.assertRaises(frappe.ValidationError, sourcing_run.start, products=5)
		enqueue.assert_not_called()
		self.assertEqual(frappe.db.count("Sourcing Run"), 1)

	def test_only_admin_and_system_manager_may_start_or_read(self):
		user = make_user("Operations")
		with self.set_user(user):
			self.assertRaises(frappe.PermissionError, sourcing_run.start_now, 5)
			self.assertRaises(frappe.PermissionError, sourcing_run.latest)

	def test_latest_reports_the_last_run(self):
		user = make_user("Admin")
		run = run_with(5)
		run.update({
			"status": "Failed",
			"started_by": user,
			"summary": frappe.as_json({"pull": {"added": 4}, "gates": {"stopped": 2}, "demand": {"stopped": "not set: max_bsr"}, "rank": {"shown": 3}}),
			"errors": "match: product 511: Traceback (most recent call last):\n  ValueError: x\n",
		})
		run.save(ignore_permissions=True)
		latest = sourcing_run.latest()
		self.assertEqual(
			{key: latest[key] for key in ("status", "products_asked", "started_by", "pulled", "shown", "stopped_at", "stopped")},
			{"status": "Failed", "products_asked": 5, "started_by": "Admin", "pulled": 4, "shown": 3, "stopped_at": ["match", "demand"], "stopped": {"demand": "not set: max_bsr"}},
		)
		self.assertIn("ValueError", latest["errors"])

	def test_latest_is_none_before_any_run(self):
		self.assertIsNone(sourcing_run.latest())

	def test_a_manual_run_does_not_take_the_nights_place(self):
		frappe.get_doc({"doctype": "Sourcing Run", "status": "Done", "started": datetime(2026, 11, 25, 0, 30), "summary": "{}", "products_asked": 3}).insert(ignore_permissions=True)
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 1)):
			sourcing_run.nightly()
		enqueue.assert_called_once_with("sales_engine.sourcing.run.start", queue="long", timeout=14400)

	def test_a_run_running_past_the_timeout_is_failed_and_a_manual_run_is_accepted(self):
		dead = run_with(3)
		dead.db_set("started", add_to_date(now_datetime(), seconds=-14401))
		with patch("frappe.enqueue") as enqueue, patch("frappe.sendmail") as sendmail:
			sourcing_run.start_now(5)
		enqueue.assert_called_once()
		sendmail.assert_called_once()
		dead.reload()
		self.assertEqual(dead.status, "Failed")
		self.assertIn("The run never finished", dead.errors)

	def test_start_fails_a_dead_run_before_it_checks(self):
		dead = run_with(3)
		dead.db_set("started", add_to_date(now_datetime(), seconds=-14401))
		with (
			patch("sales_engine.sourcing.pull.run"), patch("sales_engine.sourcing.gates.run"), patch("sales_engine.sourcing.match.run"),
			patch("sales_engine.sourcing.demand.run"), patch("sales_engine.sourcing.price.run"), patch("sales_engine.sourcing.rank.run"), patch("frappe.sendmail"),
		):
			done = frappe.get_doc("Sourcing Run", sourcing_run.start())
		self.assertEqual(done.status, "Done")
		self.assertEqual(frappe.db.get_value("Sourcing Run", dead.name, "status"), "Failed")

	def test_nightly_fails_a_dead_run_even_when_the_nightly_run_is_off(self):
		set_single("Sales Engine Settings", {"nightly_run": 0})
		dead = run_with(3)
		dead.db_set("started", datetime(2026, 11, 25, 9))
		with patch("frappe.enqueue") as enqueue, patch("frappe.sendmail"), patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 14)):
			sourcing_run.nightly()
		enqueue.assert_not_called()
		self.assertEqual(frappe.db.get_value("Sourcing Run", dead.name, "status"), "Failed")

	def test_nightly_waits_for_a_running_manual_run_then_catches_up(self):
		manual = run_with(3)
		manual.db_set("started", datetime(2026, 11, 25, 0, 30))
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 1)):
			sourcing_run.nightly()
		enqueue.assert_not_called()
		manual.db_set("status", "Done")
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 2)):
			sourcing_run.nightly()
		enqueue.assert_called_once_with("sales_engine.sourcing.run.start", queue="long", timeout=14400)

	def test_nightly_runs_once_a_day(self):
		frappe.get_doc({"doctype": "Sourcing Run", "status": "Done", "started": datetime(2026, 11, 25, 1), "summary": "{}"}).insert(ignore_permissions=True)
		with patch("frappe.enqueue") as enqueue, patch("sales_engine.sourcing.run.now_datetime", return_value=datetime(2026, 11, 25, 5)):
			sourcing_run.nightly()
		enqueue.assert_not_called()

	def test_a_manual_run_needs_no_products_per_category(self):
		set_single("Sales Engine Settings", {"products_per_category": None})
		with patched_api(Shelves({CATEGORY: PETS, KITCHEN: POTS})):
			pull.run(run_with(2))
		self.assertEqual(pulled_ids(), ["511", "521"])

	def test_the_nightly_run_starts_once_a_day_and_a_manual_run_does_not_count(self):
		frappe.get_doc({"doctype": "Sourcing Run", "status": "Done", "started": now_datetime(), "summary": "{}", "products_asked": 3}).insert(ignore_permissions=True)
		steps = [patch(f"sales_engine.sourcing.{step}.run") for step in ("pull", "gates", "match", "demand", "price", "rank")]
		with steps[0] as pulled, steps[1], steps[2], steps[3], steps[4], steps[5], patch("frappe.sendmail"):
			self.assertEqual(frappe.db.get_value("Sourcing Run", sourcing_run.start(), "status"), "Done")
			self.assertRaises(frappe.ValidationError, sourcing_run.start)
		self.assertEqual(frappe.parse_json(frappe.local.message_log[-1])["message"], "The nightly sourcing run has already started today.")
		self.assertEqual(pulled.call_count, 1)
		self.assertEqual(frappe.db.count("Sourcing Run"), 2)

	def stuck(self):
		return frappe.get_doc({"doctype": "Sourcing Candidate", "customer": CUSTOMER, "offer_id": "511", "status": "Stopped", "stopped_step": "demand", "stop_reason": "not enough data: BSR", "retry": 1}).insert(ignore_permissions=True)

	def start_with_steps_patched(self, **kwargs):
		steps = [patch(f"sales_engine.sourcing.{step}.run") for step in ("pull", "gates", "match", "demand", "price", "rank")]
		with patch("frappe.sendmail"):
			for step in steps:
				step.start()
			try:
				return frappe.get_doc("Sourcing Run", sourcing_run.start(**kwargs))
			finally:
				for step in steps:
					step.stop()

	def test_skip_retries_leaves_stopped_products_alone(self):
		candidate = self.stuck()
		run = self.start_with_steps_patched(products=5, skip_retry="1")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, ["status", "retry"]), ("Stopped", 1))
		self.assertEqual(run.skip_retry, 1)
		self.assertEqual(frappe.parse_json(run.progress)["retry"]["skipped"], "retries off")
		self.assertEqual(sourcing_run.latest()["skip_retry"], 1)

	def test_without_skip_retries_stopped_products_are_retried(self):
		candidate = self.stuck()
		run = self.start_with_steps_patched(products=5)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, ["status", "retry"]), ("Matched", 0))
		self.assertEqual(run.skip_retry, 0)
		self.assertNotIn("skipped", frappe.parse_json(run.progress)["retry"])

	def test_queue_passes_skip_retry_through(self):
		for sent, passed in ((None, 0), ("0", 0), ("1", 1), (True, 1)):
			with patch("frappe.enqueue") as enqueue:
				sourcing_run.queue(3, "Administrator", 0, sent)
			self.assertEqual(enqueue.call_args.kwargs["skip_retry"], passed)
