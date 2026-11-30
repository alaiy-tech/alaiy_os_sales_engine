import frappe
from alaiy_os_commerce.curation import make_item_as_system
from alaiy_os_connector_amazon_sp_api.spapi import listings
from frappe.tests import IntegrationTestCase

from sales_engine.patches import design_level_match
from sales_engine.tests.sourcing_fixtures import STORE, designed, gated, no_commit, product, set_single, set_up_store, variant


def card(offer_id, status, stopped_step=None):
	candidate = gated(product(offer_id, [variant(f"{offer_id}1", "Red"), variant(f"{offer_id}2", "Blue")]))
	candidate.update({"status": status, "stopped_step": stopped_step, "stop_reason": "x" if stopped_step else None, "score": 9, "rank": 1})
	candidate.append("matches", {"asin": "B0RED", "design": "D1"})
	candidate.append("checks", {"step": "demand", "check": "Demand", "result": "fail", "reason": "low", "variant_id": f"{offer_id}2"})
	for row in candidate.variants:
		row.update({"asin": "B0RED", "lane": "proven", "bsr": 9000, "launch_price": 649, "landed_cost": 270.3, "missing": '["buy_box", "stock"]', "cost_lines": '{"unit": 230}'})
	candidate.variants[1].passed = 0
	return designed(candidate, [("D1", "Ball", "Matched", [row.variant_id for row in candidate.variants])])


class TestDesignLevelMatchPatch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def cards(self):
		return card("8101", "Shown"), card("8102", "Stopped", "price"), card("8103", "Stopped", "gates"), card("8104", "Approved")

	def test_rematch_sends_undecided_cards_back_and_leaves_decided_ones(self):
		shown, stopped_price, stopped_gates, approved = self.cards()
		design_level_match.rematch()
		status = lambda c: frappe.db.get_value("Sourcing Candidate", c.name, "status")
		self.assertEqual([status(c) for c in (shown, stopped_price, stopped_gates, approved)], ["Shortlisted", "Shortlisted", "Stopped", "Approved"])
		shown.reload()
		self.assertEqual((len(shown.matches), len(shown.designs), shown.new_listing, shown.score, shown.rank, shown.stop_reason), (0, 0, 0, 0, 0, None))
		self.assertEqual({c.step for c in shown.checks}, {"gates"})
		self.assertTrue(all(r.passed and not r.asin and not r.design and not r.launch_price and not r.lane and not r.cost_lines for r in shown.variants))
		self.assertEqual(frappe.parse_json(shown.variants[0].missing), ["stock"])
		approved.reload()
		self.assertEqual((len(approved.matches), approved.variants[0].asin), (1, "B0RED"))

	def test_a_variant_that_failed_the_gates_stays_out(self):
		shown = self.cards()[0]
		shown.append("checks", {"step": "gates", "check": "Stock", "result": "fail", "reason": "low", "variant_id": "81012"})
		shown.append("checks", {"step": "gates", "check": "Stock", "result": "not checked", "reason": "not checked: NayaGlobal gives no stock", "variant_id": "81011"})
		shown.save(ignore_permissions=True)
		design_level_match.rematch()
		shown.reload()
		self.assertEqual({r.variant_id: r.passed for r in shown.variants}, {"81011": 1, "81012": 0})

	def test_rematch_discards_new_listing_drafts(self):
		from sales_engine.tests.test_listing_draft import store_connection

		store_connection()
		shown = self.cards()[0]
		shown.update({"new_listing": 1, "listing_status": "Drafted", "listing_error": "x"})
		for row in shown.variants:
			row.item = make_item_as_system(row.supplier_product)
			listings.draft_listing(row.item, title="Ball", price=649, quantity=0, product=row.item, images=[{"url": "/files/m.png", "is_main": 1}], connection=STORE, ignore_permissions=True)
		shown.save(ignore_permissions=True)
		skus = [row.item for row in shown.variants]
		design_level_match.rematch()
		shown.reload()
		self.assertFalse(any(frappe.db.exists("Amazon Product Listing", sku) for sku in skus))
		self.assertEqual((shown.listing_status, shown.listing_error, [r.item for r in shown.variants]), (None, None, [None, None]))

	def test_rematch_is_safe_to_run_twice_and_keeps_manual_cost(self):
		shown = self.cards()[0]
		frappe.db.set_value("Sourcing Candidate Variant", shown.variants[0].name, "manual_landed_cost", 250)
		design_level_match.rematch()
		design_level_match.rematch()
		shown.reload()
		self.assertEqual((shown.status, shown.variants[0].manual_landed_cost), ("Shortlisted", 250))

	def test_settings_are_set_for_design_matching(self):
		set_single("Sales Engine Settings", {"match_results": 5, "match_max_images": 20, "match_max_designs": 0, "match_phrases": 0, "phrase_model": "", "phrase_max_tokens": 0})
		design_level_match.settings()
		s = frappe.get_single("Sales Engine Settings")
		self.assertEqual((s.match_results, s.match_max_images, s.match_max_designs, s.match_phrases, s.phrase_model, s.phrase_max_tokens), (10, 31, 20, 3, "claude-haiku-5-5", 1000))
		set_single("Sales Engine Settings", {"match_max_designs": 12, "phrase_model": "claude-other"})
		design_level_match.settings()
		s = frappe.get_single("Sales Engine Settings")
		self.assertEqual((s.match_max_designs, s.phrase_model), (12, "claude-other"))
