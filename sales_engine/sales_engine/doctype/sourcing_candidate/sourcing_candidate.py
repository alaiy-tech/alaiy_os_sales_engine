from frappe.model.document import Document


class SourcingCandidate(Document):
	def before_save(self):
		self.passing_variants = sum(1 for row in self.variants if row.passed)
