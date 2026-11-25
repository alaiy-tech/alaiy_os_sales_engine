frappe.ui.form.on("Sourcing Candidate", {
	refresh(frm) {
		if (!frappe.user.has_role(["Admin", "System Manager"])) return;
		frm.add_custom_button(__("Set landed cost"), () => {
			const dialog = new frappe.ui.Dialog({
				title: __("Set landed cost"),
				fields: [
					{
						fieldname: "variant_id",
						fieldtype: "Select",
						label: __("Variant"),
						options: frm.doc.variants.map((row) => row.variant_id),
						reqd: 1,
					},
					{
						fieldname: "amount",
						fieldtype: "Currency",
						label: __("Landed cost per unit"),
						description: __("Leave empty to go back to NayaGlobal's estimate."),
					},
				],
				primary_action_label: __("Set and price again"),
				primary_action(values) {
					frappe.call({
						method: "sales_engine.sourcing.price.set_landed_cost",
						args: { candidate: frm.doc.name, variant_id: values.variant_id, amount: values.amount || "" },
						freeze: true,
						callback: (r) => {
							dialog.hide();
							frappe.show_alert(__("Priced again: {0}", [r.message.status]));
							frm.reload_doc();
						},
					});
				},
			});
			dialog.show();
		});
	},
});
