from odoo import api, fields, models

from .common import require_internal


class StockMove(models.Model):
    _inherit = 'stock.move'

    tha_packaging_adjustment_token = fields.Char(index='btree_not_null', readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        if any('tha_packaging_adjustment_token' in vals for vals in vals_list) or self.env.context.get(
            'default_tha_packaging_adjustment_token',
        ):
            require_internal(self.env)
        return super().create(vals_list)

    def write(self, vals):
        if 'tha_packaging_adjustment_token' in vals:
            require_internal(self.env)
        return super().write(vals)
