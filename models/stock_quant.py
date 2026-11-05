from odoo import _, models
from odoo.exceptions import UserError

from .common import require_manager


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    def tha_action_download_packaging_counts(self):
        require_manager(self.env)
        if any(not quant.id for quant in self):
            raise UserError(_('Save inventory lines before downloading a count sheet.'))
        return {
            'type': 'ir.actions.act_window', 'name': _('Download Packaging Count Sheet'),
            'res_model': 'tha.inventory.count.download', 'view_mode': 'form', 'target': 'new',
            'context': {'default_quant_ids': [(6, 0, self.ids)]},
        }

    def tha_action_upload_packaging_counts(self):
        require_manager(self.env)
        return {
            'type': 'ir.actions.act_window', 'name': _('Upload Packaging Counts'),
            'res_model': 'tha.inventory.count.upload', 'view_mode': 'form', 'target': 'new',
            'context': {'default_company_id': self.env.company.id},
        }
