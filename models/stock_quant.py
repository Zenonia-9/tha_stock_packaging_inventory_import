from odoo import _, models
from odoo.exceptions import UserError

from .common import require_internal, require_manager


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    def _get_inventory_move_values(self, qty, location_id, location_dest_id, package_id=False, package_dest_id=False):
        vals = super()._get_inventory_move_values(qty, location_id, location_dest_id, package_id, package_dest_id)
        token = self.env.context.get('_tha_packaging_adjustment_token')
        if token:
            require_internal(self.env)
            vals['tha_packaging_adjustment_token'] = token
        return vals

    def tha_action_download_packaging_counts(self):
        require_manager(self.env)
        if any(not quant.id for quant in self):
            raise UserError(_('Save inventory lines before downloading a count sheet.'))
        return {
            'type': 'ir.actions.act_window', 'name': _('Download Counts'),
            'res_model': 'tha.inventory.count.download', 'view_mode': 'form', 'target': 'new',
            'context': {'default_quant_ids': [(6, 0, self.ids)]},
        }

    def tha_action_upload_packaging_counts(self):
        require_manager(self.env)
        return {
            'type': 'ir.actions.act_window', 'name': _('Upload Counts'),
            'res_model': 'tha.inventory.count.upload', 'view_mode': 'form', 'target': 'new',
            'context': {'default_company_id': self.env.company.id},
        }
