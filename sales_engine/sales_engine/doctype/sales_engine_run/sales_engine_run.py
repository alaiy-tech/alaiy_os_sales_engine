import frappe
from frappe.model.document import Document


class SalesEngineRun(Document):
	"""Append-only: written once per turn by sales_engine.api, never edited."""

	def validate(self):
		if not self.is_new():
			frappe.throw("Sales Engine Run rows cannot be edited.", frappe.PermissionError)
