from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.listing import draft
from sales_engine.proposals import apply, create, decide, sources
from sales_engine.sourcing import approve
from sales_engine.tests.sourcing_fixtures import CUSTOMER, no_commit, set_single, set_up_store
from sales_engine.tests.test_sourcing_approve import APPLY_USER, DETAIL, PROPOSAL, shown

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"


def estimate(product_id, variant_id, shipping_mode):
	return {"unit": {"total": 230.0 if variant_id == "21" else 900.0}, "duty": None}


class TestProposalSourcing(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		if not frappe.db.exists("User", APPLY_USER):
			frappe.get_doc({"doctype": "User", "email": APPLY_USER, "first_name": "Apply", "send_welcome_email": 0}).insert(ignore_permissions=True)
		set_single("Sales Engine Settings", {"apply_user": APPLY_USER, "live_writes": 0})
		self.candidate = shown()
		self.patches = {
			"detail": patch("sales_engine.sourcing.nayaglobal.product_detail", return_value=DETAIL),
			"estimate": patch("sales_engine.sourcing.nayaglobal.cost_estimate", side_effect=estimate),
			"fee": patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
			"summary": patch("alaiy_os_connector_amazon_sp_api.spapi.pricing.competitive_summary", return_value={}),
			"create_listing": patch(f"{LISTINGS}.create_listing", side_effect=AssertionError("sent")),
			"update_listing": patch(f"{LISTINGS}.update_listing", side_effect=AssertionError("sent")),
			"create_asin": patch(f"{LISTINGS}.create_asin", side_effect=AssertionError("sent")),
			"preview": patch(f"{LISTINGS}.preview_asin_creation", return_value={"ready": True, "blockers": []}),
			"request": patch("sales_engine.sourcing.nayaglobal.requests.request", side_effect=AssertionError("sent")),
			"enqueue": patch("frappe.enqueue"),
			"draft": patch("sales_engine.listing.draft.draft"),
		}
		self.mocks = {name: p.start() for name, p in self.patches.items()}

	def tearDown(self):
		for p in self.patches.values():
			p.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def new_listing(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		result = approve.approve(self.candidate.name, ["21", "22"], {}, 1, 1)
		self.mocks["draft"].return_value = (result["items"], {sku: {"model": "claude-listing-test", "photos_kept": [], "photos_dropped": [], "error": None} for sku in result["items"]})
		return result

	def publish_listings(self):
		return frappe.get_all(PROPOSAL, {"kind": "publish_listing", "sourcing_candidate": self.candidate.name}, ["name", "sku", "status"], order_by="creation asc")

	def test_draft_again_adds_to_the_log_and_reuses_the_open_publish_listing(self):
		result = self.new_listing()
		name = result["proposals"][0]
		apply.run(name)
		first = self.publish_listings()
		self.assertEqual(len(first), 2)

		draft.run(self.candidate.name)
		proposal = frappe.get_doc(PROPOSAL, name)
		runs = frappe.parse_json(proposal.result)["runs"]
		self.assertEqual(len(runs), 2)
		self.assertEqual(list(runs[1]["skus"]), result["items"])
		self.assertEqual(self.publish_listings(), first)
		self.assertEqual(proposal.follow_up, first[0].name)

	def test_a_failed_draft_fails_the_apply_and_logs_the_error(self):
		name = self.new_listing()["proposals"][0]
		self.mocks["draft"].side_effect = ValueError("listing copy failed: no reply")
		apply.run(name)
		proposal = frappe.get_doc(PROPOSAL, name)
		self.assertEqual(proposal.status, "Failed")
		self.assertIn("listing copy failed: no reply", proposal.error)
		runs = frappe.parse_json(proposal.result)["runs"]
		self.assertEqual(len(runs), 1)
		self.assertIn("listing copy failed: no reply", runs[0]["error"])
		self.assertEqual(runs[0]["skus"], {})
		self.assertEqual(self.publish_listings(), [])
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Failed")

	def gst(self):
		gates = frappe.get_single("Sourcing Gates")
		gates.append("gst_rates", {"category": "pet-supplies", "rate": 18})
		gates.save(ignore_permissions=True)

	def add_variants(self, variant_ids):
		proposal = sources.propose_variants(self.candidate.name, variant_ids)
		decide.decide(proposal.name, "approve")
		return proposal

	def test_add_variants_makes_list_product_for_passing_variants_only(self):
		self.gst()
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		candidate.append("checks", {"step": "price", "check": "Price", "result": "fail", "reason": "stale", "variant_id": "21"})
		candidate.save(ignore_permissions=True)
		proposal = sources.propose_variants(self.candidate.name, ["21", "22"])
		self.assertEqual((proposal.kind, proposal.status, proposal.created_by_kind, proposal.sourcing_candidate), ("add_variants", "Open", "rules", self.candidate.name))
		self.assertEqual(frappe.parse_json(proposal.payload), {"variant_ids": ["21", "22"]})

		decide.decide(proposal.name, "approve")
		apply.run(proposal.name)

		proposal.reload()
		self.assertEqual((proposal.status, proposal.error), ("Applied", None))
		outcome = frappe.parse_json(proposal.result)["variants"]
		self.assertEqual((outcome["21"]["result"], outcome["22"]["result"]), ("pass", "fail"))
		self.assertNotIn("proposal", outcome["22"])
		listed = frappe.get_all(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}, ["name", "sku", "status", "created_by_kind", "customer", "payload"])
		self.assertEqual(len(listed), 1)
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((listed[0].sku, listed[0].status, listed[0].created_by_kind, listed[0].customer), (rows["21"].item, "Open", "apply", CUSTOMER))
		offer = frappe.parse_json(listed[0].payload)
		self.assertEqual((offer["asin"], offer["price"], offer["quantity"]), ("B0RED", 649, 30))
		self.assertEqual(outcome["21"]["proposal"], listed[0].name)
		self.assertEqual(proposal.follow_up, listed[0].name)
		self.assertEqual((rows["21"].kept, rows["22"].kept), (1, 0))
		self.assertFalse(rows["22"].item)
		self.mocks["create_listing"].assert_not_called()
		reasons = [c.reason for c in frappe.get_doc("Sourcing Candidate", self.candidate.name).checks if c.step == "price" and c.variant_id == "21"]
		self.assertEqual(len(reasons), 2)
		self.assertNotIn("stale", reasons)

	def test_a_partway_failure_leaves_nothing_behind_and_approving_again_makes_one(self):
		self.gst()
		self.mocks["estimate"].side_effect = lambda product_id, variant_id, mode: {"unit": {"total": 230.0}, "duty": None}
		self.mocks["detail"].return_value = {"id": "2001", "variants": [{"id": "21", "stock": 50}, {"id": "22", "stock": None}]}
		items_before = frappe.db.count("Item")
		proposal = self.add_variants(["21", "22"])
		apply.run(proposal.name)
		proposal.reload()
		self.assertEqual(proposal.status, "Failed")
		self.assertIn("no stock for variant 22", proposal.error)
		self.assertEqual(frappe.db.count("Item"), items_before)
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 0)
		self.assertFalse(any(row.kept or row.item for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants))

		self.mocks["detail"].return_value = DETAIL
		decide.decide(proposal.name, "approve")
		apply.run(proposal.name)
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposal.name, "status"), "Applied")
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 2)

	def test_add_variants_skips_a_variant_kept_since_it_was_proposed(self):
		self.gst()
		proposal = self.add_variants(["21"])
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "21"}, "kept", 1)
		apply.run(proposal.name)
		outcome = frappe.parse_json(frappe.db.get_value(PROPOSAL, proposal.name, "result"))["variants"]
		self.assertEqual(outcome["21"]["result"], "skipped")
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 0)
		self.assertRaises(frappe.ValidationError, sources.propose_variants, self.candidate.name, ["21"])

	def test_add_variants_refuses_a_new_listing(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		self.assertRaises(frappe.ValidationError, sources.propose_variants, self.candidate.name, ["21"])
		name = create.create("add_variants", CUSTOMER, "rules", {"variant_ids": ["21"]}, "test", status="Approved", decided_by="Administrator", sourcing_candidate=self.candidate.name).name
		apply.run(name)
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "status"), "Failed")
		self.assertIn("new listing", frappe.db.get_value(PROPOSAL, name, "error"))
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 0)

	def test_a_publish_listing_that_cannot_be_made_is_logged_and_draft_never_raises(self):
		name = self.new_listing()["proposals"][0]
		self.mocks["preview"].side_effect = RuntimeError("definitions down")
		apply.run(name)
		proposal = frappe.get_doc(PROPOSAL, name)
		self.assertEqual(proposal.status, "Failed")
		self.assertIn("definitions down", proposal.error)
		runs = frappe.parse_json(proposal.result)["runs"]
		self.assertIn("definitions down", runs[0]["error"])
		self.assertEqual(len(runs[0]["skus"]), 2)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafted")

		draft.run(self.candidate.name)
		self.assertEqual(len(frappe.parse_json(frappe.db.get_value(PROPOSAL, name, "result"))["runs"]), 2)

	def test_propose_variants_refuses_an_unknown_variant(self):
		self.assertRaises(frappe.ValidationError, sources.propose_variants, self.candidate.name, ["99"])
