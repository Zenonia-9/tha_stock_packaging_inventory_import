from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    for name in (
        'valuation_evidence_menu', 'valuation_evidence_finance_menu',
        'valuation_resolution_finance_menu',
    ):
        menu = env.ref(f'tha_stock_packaging_inventory_import.{name}', raise_if_not_found=False)
        if menu and menu._name == 'ir.ui.menu':
            menu.unlink()
