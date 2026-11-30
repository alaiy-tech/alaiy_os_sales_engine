import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import page
from sales_engine.tests.sourcing_fixtures import CUSTOMER, no_commit, set_up_store
from sales_engine.tests.test_sourcing_records import make_user


def shown(offer_id, rank):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": "Shown",
		"rank": rank,
		"parent_asin": "B0PARENT",
		"family_reason": "same shell",
		"variants": [{
			"variant_id": f"{offer_id}-1",
			"passed": 1,
			"asin": "B0RED",
			"launch_price": 649,
			"gross_margin": 157.8,
			"gross_margin_pct": 30.58,
			"net_margin": 122.0,
			"net_margin_pct": 23.64,
		}],
	}).insert(ignore_permissions=True)


def show_fields(*fields):
	settings = frappe.get_single("Sales Engine Settings")
	settings.card_fields = []
	for field in fields:
		settings.append("card_fields", {"field": field})
	settings.save(ignore_permissions=True)


class TestSourcingPage(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_cards_carry_only_the_chosen_fields(self):
		shown("3001", 1)
		show_fields("variant_money")
		card = page.cards()[0]
		self.assertNotIn("amazon_family", card)
		self.assertEqual(card["variants"][0]["launch_price"], 649)
		self.assertNotIn("asin", card["variants"][0])

	def test_operations_never_get_net_margin(self):
		shown("3002", 1)
		show_fields("variant_money")
		frappe.set_user(make_user("Operations"))
		row = page.cards()[0]["variants"][0]
		self.assertNotIn("net_margin", row)
		self.assertNotIn("net_margin_pct", row)
		self.assertEqual(row["passes_net_gate"], "pass")
		frappe.set_user(make_user("Admin"))
		self.assertEqual(page.cards()[0]["variants"][0]["net_margin"], 122.0)

	def test_cards_are_in_rank_order(self):
		shown("3003", 2)
		shown("3004", 1)
		self.assertEqual([card["offer_id"] for card in page.cards()], ["3004", "3003"])

	def test_store_agent_cannot_read_cards(self):
		frappe.set_user(make_user("Store Agent"))
		self.assertRaises(frappe.PermissionError, page.cards)

	def test_a_missing_stock_shows_as_empty_not_zero(self):
		candidate = shown("3005", 1)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": candidate.name}, {"stock": 0, "missing": '["stock"]'})
		show_fields("variant_stock")
		self.assertIsNone(page.cards()[0]["variants"][0]["stock"])

	def test_a_card_lists_each_design_with_its_amazon_links(self):
		candidate = shown("3006", 1)
		candidate.append("variants", {"variant_id": "3006-2", "passed": 1, "similar_asin": "B0SIMB"})
		candidate.append("variants", {"variant_id": "3006-3", "passed": 0})
		candidate.update({"new_listing": 1, "designs": [
			{"design": "D1", "label": "Red ball", "outcome": "Matched", "outcome_reason": "same shell", "parent_asin": "B0PARENT", "phrases": '["red cat ball"]'},
			{"design": "D2", "label": "Chicken", "outcome": "Gap", "outcome_reason": "the item is sold only inside a bundle", "evidence_asin": "B0BUNDLE", "decision": "Rejected", "reject_reason": "No"},
		]})
		for row, design in zip(candidate.variants, ("D1", "D2", "D2")):
			row.design = design
		candidate.save(ignore_permissions=True)
		show_fields("variant_amazon")
		card = page.cards()[0]
		self.assertTrue(card["new_listing"])
		self.assertNotIn("amazon_family", card)
		d1, d2 = card["designs"]
		self.assertEqual((d1["design"], d1["label"], d1["outcome"], d1["reason"], d1["phrases"]), ("D1", "Red ball", "Matched", "same shell", ["red cat ball"]))
		self.assertEqual((d1["family_url"], d1["evidence_url"], d1["variant_ids"]), ("https://www.amazon.in/dp/B0PARENT", None, ["3006-1"]))
		self.assertEqual((d2["evidence_asin"], d2["evidence_url"], d2["family_url"]), ("B0BUNDLE", "https://www.amazon.in/dp/B0BUNDLE", None))
		self.assertEqual((d2["decision"], d2["reject_reason"], d2["variant_ids"]), ("Rejected", "No", ["3006-2"]))
		self.assertEqual([v["design"] for v in card["variants"]], ["D1", "D2"])
		self.assertEqual(card["variants"][1]["similar_url"], "https://www.amazon.in/dp/B0SIMB")

	def test_a_card_without_designs_has_an_empty_list(self):
		shown("3007", 1)
		self.assertEqual(page.cards()[0]["designs"], [])
