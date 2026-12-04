import frappe


def execute():
	frappe.db.sql("update `tabSourcing Candidate` set listing_status='Waiting for Claude' where listing_status='Drafting'")
