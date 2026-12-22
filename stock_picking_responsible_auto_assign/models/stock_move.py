# Copyright 2026 Jarsa
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from odoo import fields, models


class StockMove(models.Model):
    _inherit = "stock.move"

    def _action_assign(self, force_qty=False):
        ready_before = self.picking_id.filtered(lambda p: p.state == "assigned")
        res = super()._action_assign(force_qty=force_qty)
        # The time of the responsible runs only while there is work to do
        (self.picking_id - ready_before).filtered(
            lambda p: p.user_id
            and p.state == "assigned"
            and p.picking_type_id.responsible_assign_mode == "ready"
        ).sudo().write(
            {
                "responsible_assign_date": fields.Datetime.now(),
                "responsible_start_date": False,
            }
        )
        # Every reservation (button, scheduler, confirmation, backorder) ends
        # here, so this is the single place where a transfer becomes ready.
        self.picking_id.filtered(
            lambda p: p.picking_type_id.responsible_assign_mode == "ready"
            and p._is_fully_reserved()
        )._auto_assign_responsible()
        return res
