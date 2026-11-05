from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.common import require_manager


class InventoryCountDownload(models.TransientModel):
    _name = 'tha.inventory.count.download'
    _description = 'Download packaging count sheet'

    company_id = fields.Many2one('res.company', default=lambda self: self.env.company, readonly=True)
    quant_ids = fields.Many2many('stock.quant', readonly=True)
    selected_count = fields.Integer(compute='_compute_selected_count')
    all_products = fields.Boolean(string='All Products', default=False,
                                  help='Include products without inventory lines at every selected location.')
    location_ids = fields.Many2many('stock.location', string='Locations',
                                domain="[('usage', '=', 'internal'), ('active', '=', True), ('company_id', '=', company_id)]")

    @api.depends('quant_ids')
    def _compute_selected_count(self):
        for wizard in self:
            wizard.selected_count = len(wizard.quant_ids)

    def action_download(self):
        self.ensure_one()
        require_manager(self.env)
        if self.company_id != self.env.company:
            raise UserError(_('Switch back to the company used by this download.'))
        templates = self.env['tha.inventory.count.template']
        template = (templates._export_quants(self.quant_ids) if self.quant_ids
                    else templates._export_locations(self.location_ids, all_products=self.all_products))
        return template.download_action()
