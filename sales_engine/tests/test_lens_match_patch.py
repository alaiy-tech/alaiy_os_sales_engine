import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.patches import lens_match
from sales_engine.tests.sourcing_fixtures import gated, no_commit, product, set_single, set_up_store, variant


class TestLensMatchPatch(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.db.sql("create table if not exists `tabSourcing Candidate Design` (name varchar(140) primary key, parent varchar(140))")

	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_a_card_matched_by_design_goes_back_to_shortlisted(self):
		candidate = gated(product("9101", [variant("91011", "Red"), variant("91012", "Blue")]))
		candidate.update({"status": "Shown", "new_listing": 1, "score": 5, "rank": 2})
		candidate.append("checks", {"step": "gates", "check": "Stock", "result": "not checked", "variant_id": "91011"})
		candidate.append("checks", {"step": "match", "check": "Pairing", "result": "fail", "variant_id": "91012"})
		candidate.append("matches", {"asin": "B0RED"})
		candidate.variants[0].update({"asin": "B0RED", "launch_price": 649, "lane": "proven"})
		candidate.variants[1].passed = 0
		candidate.save(ignore_permissions=True)
		frappe.db.sql("insert into `tabSourcing Candidate Design` (name, parent) values (%s, %s)", ("d-test-9101", candidate.name))
		lens_match.reset_design_cards()
		candidate.reload()
		self.assertEqual((candidate.status, candidate.new_listing, candidate.score, candidate.rank, len(candidate.matches)), ("Shortlisted", 0, 0, 0, 0))
		self.assertEqual({c.step for c in candidate.checks}, {"gates"})
		self.assertEqual([r.passed for r in candidate.variants], [1, 1])
		self.assertEqual((candidate.variants[0].asin, candidate.variants[0].launch_price, candidate.variants[0].lane), (None, 0, None))

	def test_a_card_never_matched_by_design_is_left_alone(self):
		candidate = gated(product("9102", [variant("91021", "Red")]))
		candidate.update({"status": "Shown", "score": 5})
		candidate.save(ignore_permissions=True)
		lens_match.reset_design_cards()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, "status"), "Shown")

	def test_settings_are_set_for_lens(self):
		set_single("Sales Engine Settings", {"lens_country": "", "match_max_images": 20})
		lens_match.settings()
		s = frappe.get_single("Sales Engine Settings")
		self.assertEqual((s.lens_country, s.match_max_images), ("in", 31))
