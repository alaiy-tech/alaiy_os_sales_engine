import frappe
from frappe import _
from frappe.model.document import Document

AFTER_DECISION = {"status", "result", "applied_on", "limits_version_at_apply", "checks_at_apply", "checks_detail_at_apply"}
REAPPROVAL = {"decided_by", "decided_on"}
NEXT_STATUS = {
	"Open": {"Approved", "Rejected"},
	"Approved": {"Applied", "Failed"},
	"Failed": {"Approved"},
	"Rejected": set(),
	"Applied": set(),
}


class SalesEngineProposal(Document):
	def before_insert(self):
		if self.status != "Open":
			frappe.throw(_("A new proposal must be Open."))

	def validate(self):
		before = self.get_doc_before_save()
		if not before or (before.status == "Open" and self.status == "Open"):
			return
		if self.status != before.status and self.status not in NEXT_STATUS[before.status]:
			frappe.throw(_("A proposal cannot go from {0} to {1}.").format(before.status, self.status))
		if before.status == "Open":
			return
		allowed = AFTER_DECISION | REAPPROVAL if before.status == "Failed" and self.status == "Approved" else AFTER_DECISION
		changed = [
			df.fieldname for df in self.meta.fields
			if df.fieldname not in allowed and (self.get(df.fieldname) or before.get(df.fieldname)) and self.has_value_changed(df.fieldname)
		]
		if changed:
			frappe.throw(_("A decided proposal cannot change: {0}").format(", ".join(changed)))

	def on_trash(self):
		frappe.throw(_("Proposals are the decision log and cannot be deleted."))
