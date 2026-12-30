import base64
import csv
import io
from datetime import datetime, timedelta
from unittest.mock import patch

import openpyxl

from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.service.model import call_kw
from odoo.tests import TransactionCase, tagged

from ..models.common import internal


@tagged('post_install', '-at_install')
class TestPackagingInventory(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.unit = cls.env['uom.uom'].create({'name': 'Count ml', 'rounding': 0.01})
        cls.bottle = cls.env['uom.uom'].create({'name': 'Bottle', 'relative_uom_id': cls.unit.id, 'relative_factor': 250})
        cls.box = cls.env['uom.uom'].create({'name': 'Box', 'relative_uom_id': cls.bottle.id, 'relative_factor': 5})
        cls.sprite_box = cls.env['uom.uom'].create({'name': 'Box', 'relative_uom_id': cls.unit.id, 'relative_factor': 1000})
        cls.location = cls.env['stock.location'].create({
            'name': 'Packaging Count Test', 'usage': 'internal', 'company_id': cls.env.company.id,
        })
        cls.coke = cls.env['product.product'].create({
            'name': 'Count Coke', 'default_code': 'COUNT-COKE', 'is_storable': True,
            'uom_id': cls.unit.id, 'uom_ids': [Command.set([cls.box.id, cls.bottle.id])],
        })
        cls.sprite = cls.env['product.product'].create({
            'name': 'Count Sprite', 'default_code': 'COUNT-SPRITE', 'is_storable': True,
            'uom_id': cls.unit.id, 'uom_ids': [Command.set([cls.sprite_box.id, cls.bottle.id])],
        })
        cls.quants = cls.env['stock.quant'].create([
            {'product_id': cls.coke.id, 'location_id': cls.location.id, 'quantity': 5},
            {'product_id': cls.sprite.id, 'location_id': cls.location.id, 'quantity': 7},
        ])
        cls.templates = cls.env['tha.inventory.count.template']
        cls.batches = cls.env['tha.inventory.count.import']

    def _template(self, quants=None):
        return self.templates._export_quants(self.quants if quants is None else quants)

    def _edit_file(self, template, edits=None, mutate=None):
        book = openpyxl.load_workbook(io.BytesIO(base64.b64decode(template.file_data)))
        sheet = book['Counts']
        hidden = 8 + template.snapshot['max_slots'] * 2
        for row in range(2, sheet.max_row + 1):
            row_id = sheet.cell(row, hidden + 1).value
            quant_id = template.snapshot['rows'][str(row_id)]['identity']['quant_id']
            for column, value in (edits or {}).get(quant_id, {}).items():
                sheet.cell(row, column, value)
        if mutate:
            mutate(book)
        output = io.BytesIO()
        book.save(output)
        book.close()
        return output.getvalue()

    def _preview(self, template, edits=None, mutate=None):
        return self.batches._preview_upload(self._edit_file(template, edits, mutate), 'Counts.xlsx')

    def _done_count_move(self, product, source, destination, quantity, date):
        move = self.env['stock.move'].create({
            'product_id': product.id, 'product_uom_qty': quantity,
            'location_id': source.id, 'location_dest_id': destination.id, 'picked': True,
            'move_line_ids': [Command.create({
                'product_id': product.id, 'product_uom_id': product.uom_id.id,
                'location_id': source.id, 'location_dest_id': destination.id, 'quantity': quantity,
            })],
        })
        move._action_done()
        move.date = date
        return move

    def _historical_fixture(self, cost_method='standard'):
        self.env.company.partner_id.tz = 'Asia/Yangon'
        product = self.env['product.product'].create({
            'name': 'Historical Albumin', 'is_storable': True, 'uom_id': self.unit.id,
            'standard_price': 276,
        })
        if 'cost_method' in product._fields:
            product.categ_id = self.env['product.category'].create({
                'name': 'Historical count test costs', 'property_cost_method': cost_method,
            })
        supplier = self.env.ref('stock.stock_location_suppliers')
        receipt = self._done_count_move(product, supplier, self.location, 1500, datetime(2024, 10, 31, 17, 29, 59))
        later = self._done_count_move(product, supplier, self.location, 600, datetime(2024, 10, 31, 17, 30))
        quant = self.env['stock.quant'].search([
            ('product_id', '=', product.id), ('location_id', '=', self.location.id),
        ])
        return quant, receipt, later

    def _historical_preview(self, quant, count, count_date='2024-10-31'):
        data = self._edit_file(self._template(quant | self.quants), {quant.id: {5: count}})
        batch = self.batches._preview_upload(data, 'Counts.xlsx', 'historical', count_date)
        batch.action_review_valuation()
        return batch

    def test_historical_avco_preflight_blocks_mutable_receipt_value(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        self.env.company.partner_id.tz = 'Asia/Yangon'
        category = self.env['product.category'].create({
            'name': 'MB 0212 replay', 'property_cost_method': 'average', 'property_valuation': 'periodic',
        })
        product = self.env['product.product'].create({
            'name': 'Tray replay fixture', 'default_code': 'MB0212-TEST',
            'is_storable': True, 'uom_id': self.unit.id, 'categ_id': category.id,
        })
        supplier = self.env.ref('stock.stock_location_suppliers')
        inventory = product.property_stock_inventory
        receipts = {}
        moves = self.env['stock.move']
        for date, qty, stored, purchase in [
            ('2024-09-08 15:55:01', 24, 209760, True),
            ('2024-09-30 15:15:32', -16, 0, False),
            ('2024-10-06 17:26:46', 16, 142720, True),
            ('2024-10-15 17:36:50', 16, 154240, True),
            ('2024-10-31 11:03:23', -40, 374057.20, False),
            ('2024-10-31 11:03:24', 16, 149622.88, False),
            ('2024-11-17 17:06:29', 16, 156800, True),
            ('2024-12-08 13:37:11', 16, 170400, True),
        ]:
            source, dest = (self.location, inventory) if qty < 0 else (
                supplier if purchase else inventory, self.location,
            )
            move = self._done_count_move(product, source, dest, abs(qty), datetime.fromisoformat(date))
            move.value = stored
            moves |= move
            if purchase:
                receipts[move.id] = stored

        self.env['product.value'].search([('product_id', '=', product.id)]).unlink()
        product._update_standard_price()
        native_quotation = type(moves)._get_value_from_quotation

        def quotation(move, quantity, at_date=None):
            if move.id in receipts:
                return {'quantity': quantity, 'value': receipts[move.id], 'description': 'Fixture quotation'}
            return native_quotation(move, quantity, at_date)

        quant = self.env['stock.quant'].search([
            ('product_id', '=', product.id), ('location_id', '=', self.location.id),
        ])
        october = datetime(2024, 10, 31, 17, 29, 59)
        with patch.object(type(moves), '_get_value_from_quotation', quotation):
            october_value = product._run_avco(at_date=october)[1]
            batch = self._historical_preview(quant, 16, '2024-11-30')
            self.assertIn('depend on live cost', batch.line_ids.valuation_blocker)
            rows = list(csv.DictReader(io.StringIO(base64.b64decode(
                batch.valuation_stability_report,
            ).decode('utf-8-sig'))))
            self.assertEqual({int(row['Move ID']) for row in rows}, {moves[5].id})
            for row in rows:
                self.assertAlmostEqual(float(row['Original dated value']), 158940.96, places=2)
                self.assertAlmostEqual(float(row['Projected dated value']), 161805.72, places=2)
                self.assertAlmostEqual(float(row['Difference']), 2864.76, places=2)
            with self.assertRaisesRegex(UserError, 'depend on live cost'):
                batch.action_apply_historical()
            self.assertEqual(batch.state, 'preview')
            self.assertFalse(batch.move_ids)
            self.assertEqual(quant.quantity, 48)
            self.assertAlmostEqual(product._run_avco(at_date=october)[1], october_value)
            self.assertEqual(moves.mapped('value'), [209760, 0, 142720, 154240, 374057.20,
                                                     149622.88, 156800, 170400])
            action = batch.with_context(default_state='approved', default_approved_by=self.env.uid).action_resolve_valuation_blockers()
            evidence = self.env['tha.inventory.count.evidence'].search(action['domain'])
            self.assertEqual(evidence.move_id, moves[5])
            self.assertEqual(evidence.state, 'draft')
            manager = self.env['res.users'].create({
                'name': 'Inventory Evidence Requester', 'login': 'inventory.evidence.requester',
                'group_ids': [Command.set([self.env.ref('stock.group_stock_manager').id])],
            })
            with self.assertRaises(AccessError):
                evidence.with_user(manager).action_approve()
            evidence.write({'unit_cost': 10000, 'document': base64.b64encode(b'Finance fixture'),
                            'reason': 'Test archived closing valuation and approval controls'})
            evidence.action_preview_impact()
            with self.assertRaisesRegex(UserError, 'different Accounting administrator'):
                evidence.action_approve()
            evidence.action_authorize_closed_impact()
            with self.assertRaisesRegex(UserError, 'different Accounting administrator'):
                evidence.action_approve()
            evidence.unit_cost = 9933.81
            self.assertFalse(evidence.authorized_by)
            evidence.action_preview_impact()
            operational_before = product._run_avco()
            evidence.action_approve()
            self.assertFalse(batch.valuation_signature)
            self.assertEqual(product._run_avco(), operational_before)
            batch.action_review_valuation()
            self.assertFalse(batch.line_ids.valuation_blocker)
            batch.action_apply_historical()
            self.assertEqual(batch.state, 'applied')
            self.assertEqual(quant.quantity, 32)
            self.assertAlmostEqual(product._run_avco(at_date=october)[1], october_value)
            self.assertAlmostEqual(product._run_avco(at_date=batch.move_ids.date)[1], 157870.48)
            self.assertAlmostEqual(product._run_avco(at_date=batch.line_ids.valuation_reporting_at)[1], 328270.48)
            self.assertAlmostEqual(product._run_avco()[1], 323611.44)
            self.assertEqual(moves[5].value, 149622.88)

    def _mutable_inventory_receipt_fixture(self, quantity, cost, stored):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        self.env.company.partner_id.tz = 'Asia/Yangon'
        product = self.env['product.product'].create({
            'name': 'Mutable historic receipt', 'is_storable': True, 'uom_id': self.unit.id,
            'categ_id': self.env['product.category'].create({
                'name': 'Mutable historic cost', 'property_cost_method': 'average',
                'property_valuation': 'periodic',
            }).id,
        })
        receipt = self._done_count_move(product, product.property_stock_inventory, self.location,
                                        quantity, datetime(2024, 10, 31, 16))
        self.env['product.value'].search([('product_id', '=', product.id)]).unlink()
        receipt.value = stored
        product.with_context(disable_auto_revaluation=True).standard_price = cost
        quant = self.env['stock.quant'].search([
            ('product_id', '=', product.id), ('location_id', '=', self.location.id),
        ])
        return product, receipt, quant

    def test_historical_zero_value_can_clear_all_stock_without_evidence(self):
        product, receipt, quant = self._mutable_inventory_receipt_fixture(16, 0, 0)
        batch = self._historical_preview(quant, 0, '2024-11-30')
        self.assertFalse(batch.line_ids.valuation_blocker)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 0)
        self.assertEqual(product._run_avco(), (0, 0))
        self.assertEqual(receipt.value, 0)

    def test_historical_currency_noise_is_safe_until_receipts_accumulate(self):
        if self.env.company.currency_id.rounding != 0.01:
            self.skipTest('Requires a currency quantum of 0.01.')
        product, receipt, quant = self._mutable_inventory_receipt_fixture(1, 416666.67, 416666.67)
        batch = self._historical_preview(quant, 0, '2024-11-30')
        self.assertTrue(batch.line_ids.valuation_blocker, 'Nonzero cost at zero quantity is uncertain')
        cutoff = batch.cutoff - timedelta(seconds=1)
        plan = {'current_qty': 3, 'expected_operational_value': 1250000,
                'reporting_at': cutoff}
        rows = batch._valuation_stability_rows(product, plan, cutoff)
        self.assertEqual({row[-1] for row in rows}, {'Stable'})
        self.assertAlmostEqual(rows[0][-2], -0.003333333, places=7)
        second = self._done_count_move(product, product.property_stock_inventory, self.location, 1, receipt.date)
        second.value = receipt.value
        product.with_context(disable_auto_revaluation=True).standard_price = 416666.67
        rows = batch._valuation_stability_rows(product, plan, cutoff)
        self.assertEqual({row[-1] for row in rows}, {'Changes'})

    def test_historical_evidence_preserves_large_receipt_dated_value(self):
        product, receipt, quant = self._mutable_inventory_receipt_fixture(500, 2305.44, 500 * 2328.01640625)
        batch = self._historical_preview(quant, 250, '2024-11-30')
        self.assertIn('depend on live cost', batch.line_ids.valuation_blocker)
        action = batch.action_resolve_valuation_blockers()
        evidence = self.env['tha.inventory.count.evidence'].search(action['domain'])
        self.assertAlmostEqual(evidence.original_value, 1152720, places=2)
        self.assertAlmostEqual(evidence.projected_value, 1164008.20, places=2)
        evidence.write({'unit_cost': 2305.44, 'document': base64.b64encode(b'Finance fixture'),
                        'reason': 'Test approved cost against archived October closing'})
        evidence.action_preview_impact()
        evidence.action_approve()
        batch.action_review_valuation()
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 250)
        self.assertAlmostEqual(product._run_avco(at_date=batch.move_ids.date)[1], 576360, places=2)
        self.assertAlmostEqual(receipt.value, 1164008.20, places=2)
        self.assertAlmostEqual(product._run_avco()[1], receipt.value / 2, places=2)

    def test_bulk_resolution_replays_together_and_reuses_confirmed_costs(self):
        product, first, quant = self._mutable_inventory_receipt_fixture(10, 10, 110)
        product.default_code = 'PREVIEW-TEST'
        second = self._done_count_move(product, product.property_stock_inventory, self.location,
                                       10, first.date + timedelta(seconds=1))
        second.value = 110
        product.with_context(disable_auto_revaluation=True).standard_price = 10
        batch = self._historical_preview(quant, 15, '2024-11-30')
        wizard = self.env['tha.inventory.count.resolution'].search([('batch_id', '=', batch.id)])
        self.assertEqual(wizard.pending_count, 2)
        self.assertEqual(set(wizard.evidence_ids.mapped('suggested_cost')), {10})
        self.assertFalse(wizard.document)
        self.assertEqual(batch.action_open_resolution()['res_id'], wizard.id)
        self.assertFalse(wizard.requires_finance)
        self.assertTrue(wizard.can_confirm)
        self.assertEqual(wizard.preview_status, 'ready')
        self.assertIn('Closing Date Summary', wizard.preview_tables)
        self.assertIn('Product Details', wizard.preview_tables)
        self.assertIn('PREVIEW-TEST', wizard.preview_tables)
        wizard.action_show_differences()
        self.assertIn('Closing Date Summary', wizard.preview_tables)
        self.assertIn('No products with valuation differences', wizard.preview_tables)
        self.assertNotIn('PREVIEW-TEST', wizard.preview_tables)
        self.assertTrue(wizard.can_confirm)
        wizard.action_show_all_products()
        accountant = self.env['res.users'].create({
            'name': 'Accounting Batch Reviewer', 'login': 'accounting.batch.reviewer',
            'group_ids': [Command.set([self.env.ref('account.group_account_manager').id])],
        })
        self.assertFalse(accountant.has_group('stock.group_stock_manager'))
        finance_batch = batch.with_user(accountant)
        view = finance_batch.get_view(
            self.env.ref('tha_stock_packaging_inventory_import.inventory_count_import_form').id, 'form',
        )['arch']
        self.assertIn('action_view_valuation_evidence', view)
        self.assertNotIn('name="line_ids"', view)
        self.assertEqual(finance_batch.action_open_resolution()['res_id'], wizard.id)
        action = finance_batch.action_view_valuation_evidence()
        self.assertEqual(action['domain'], [('batch_id', '=', batch.id)])
        finance_evidence = self.env[action['res_model']].with_user(accountant).search(action['domain'])
        self.assertEqual(finance_evidence, wizard.evidence_ids)
        draft = wizard.evidence_ids[0]
        draft.unit_cost = -1
        self.assertFalse(wizard.preview_data)
        self.assertFalse(wizard.can_confirm)
        wizard.action_preview_all()
        self.assertEqual(wizard.preview_status, 'blocked')
        self.assertIn('nonnegative', wizard.preview_message)
        self.assertFalse(wizard.preview_tables)
        with self.assertRaises(UserError):
            wizard.action_confirm_all()
        self.assertEqual(draft.state, 'draft')
        vals = {'evidence_ids': [Command.update(record.id, {'unit_cost': 10.01})
                                 for record in wizard.evidence_ids]}
        wizard.write(vals)
        self.assertFalse(wizard.preview_failure)
        self.assertFalse(wizard.can_confirm)
        wizard.action_preview_all()
        self.assertTrue(wizard.changes_closed)
        self.assertEqual(wizard.preview_status, 'review')
        self.assertFalse(wizard.can_confirm)
        self.assertIn('Review Required', wizard.preview_tables)
        with self.assertRaisesRegex(UserError, 'different Accounting administrator'):
            wizard.action_confirm_all()
        october = next(row for row in wizard.preview_data['totals'] if row[0] == '2024-10-31')
        self.assertAlmostEqual(october[2], 0.20, places=2)
        manager = self.env['res.users'].create({
            'name': 'Inventory Batch Resolver', 'login': 'inventory.batch.resolver',
            'group_ids': [Command.set([self.env.ref('stock.group_stock_manager').id])],
        })
        with self.assertRaises(AccessError):
            wizard.with_user(manager).action_confirm_all()
        wizard.write({'evidence_ids': [Command.update(record.id, {'unit_cost': 10})
                                       for record in wizard.evidence_ids]})
        wizard.action_preview_all()
        wizard.with_user(manager).action_confirm_all()
        self.assertEqual(set(wizard.evidence_ids.mapped('state')), {'approved'})
        self.assertTrue(batch.valuation_signature)
        self.assertFalse(batch.line_ids.valuation_blocker)
        self.assertEqual((first.value, second.value), (110, 110))
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 15)
        self.assertEqual(set(finance_evidence.mapped('state')), {'approved'})

        december = self._historical_preview(quant, 16, '2024-12-31')
        self.assertFalse(december.line_ids.valuation_blocker)
        december.action_apply_historical()
        incoming = december.move_ids
        self.assertTrue(incoming.is_in)
        values = self.env['product.value'].search([('move_id', '=', incoming.id)])
        self.assertEqual(values.date, incoming.date)
        self.assertAlmostEqual(values.value, 10)
        product.with_context(disable_auto_revaluation=True).standard_price = 12
        self.assertAlmostEqual(incoming._get_value(at_date=incoming.date), 10)
        january = self._historical_preview(quant, 17, '2025-01-31')
        self.assertFalse(january.line_ids.valuation_blocker)
        self.assertFalse(january.valuation_issue_count)
        self.assertFalse(self.env['tha.inventory.count.resolution'].search([
            ('batch_id', 'in', [december.id, january.id]),
        ]))

    def test_upgrade_links_existing_drafts_without_creating_duplicates(self):
        product, first, quant = self._mutable_inventory_receipt_fixture(10, 10, 110)
        second = self._done_count_move(product, product.property_stock_inventory, self.location,
                                       10, first.date + timedelta(seconds=1))
        second.value = 110
        product.with_context(disable_auto_revaluation=True).standard_price = 10
        Evidence = self.env['tha.inventory.count.evidence']
        Workspace = self.env['tha.inventory.count.resolution']
        # Recreate the persisted state left by 1.2.9: a reviewed, blocked
        # batch with move-specific drafts and no batch resolution workspace.
        with patch.object(type(self.batches), '_sync_resolution_drafts', return_value=Evidence):
            batch = self._historical_preview(quant, 15, '2024-11-30')
        drafts = internal(Evidence).create([
            {'batch_id': batch.id, 'move_id': move.id, 'effective_at': move.date,
             'source_at': move.date, 'evidence_qty': 10, 'stored_value': 110,
             'original_value': 100, 'projected_value': 110, 'difference': 10,
             **extra}
            for move, extra in [
                (first, {}),
                (second, {'unit_cost': 9, 'reason': 'Existing Finance note',
                          'document': base64.b64encode(b'Existing supporting document')}),
            ]
        ])
        self.assertFalse(Workspace.search([('batch_id', '=', batch.id)]))
        self.assertEqual(batch.valuation_issue_count, 2)
        action = batch.action_open_resolution()
        wizard = Workspace.browse(action['res_id'])
        self.assertEqual(wizard.evidence_ids, drafts)
        self.assertEqual(drafts.mapped('suggested_cost'), [10, 10])
        self.assertEqual(drafts.mapped('unit_cost'), [10, 9])
        self.assertTrue(drafts[0].reason)
        self.assertEqual(drafts[1].reason, 'Existing Finance note')
        self.assertTrue(drafts[1].document)
        self.assertTrue(wizard.preview_data)
        self.assertEqual(batch.action_open_resolution()['res_id'], wizard.id)
        self.assertEqual(Workspace.search_count([('batch_id', '=', batch.id)]), 1)
        self.assertEqual(Evidence.search_count([('batch_id', '=', batch.id)]), 2)
        drafts[1].unit_cost = 10
        wizard.action_preview_all()
        wizard.action_confirm_all()
        self.assertEqual(set(drafts.mapped('state')), {'approved'})
        self.assertFalse(batch.line_ids.valuation_blocker)
        batch.action_review_valuation()
        self.assertEqual(wizard.evidence_ids, drafts)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 15)

    def test_historical_reference_defaults_and_is_set_at_move_creation(self):
        quant, receipt, later = self._historical_fixture()
        batch = self._historical_preview(quant, 1800, '2024-11-30')
        self.assertEqual(batch.adjustment_reference, 'Nov Closing')
        signature = batch.valuation_signature
        batch.adjustment_reference = '  Main Nov Closing  '
        self.assertEqual(batch.adjustment_reference, 'Main Nov Closing')
        self.assertEqual(batch.valuation_signature, signature)
        batch.action_apply_historical()
        move = batch.move_ids.ensure_one()
        self.assertEqual(move.inventory_name, 'Main Nov Closing')
        self.assertEqual(move.reference, 'Main Nov Closing')
        self.assertEqual(move.move_line_ids.reference, 'Main Nov Closing')
        token = move.tha_packaging_adjustment_token
        self.assertTrue(token)
        batch.adjustment_reference = 'November Closing'
        self.assertEqual(batch.move_ids, move)
        self.assertEqual(move.tha_packaging_adjustment_token, token)
        self.assertEqual(move.reference, 'November Closing')
        with self.assertRaisesRegex(UserError, 'already been confirmed or applied'):
            batch.action_apply_historical()

    def test_rename_applied_legacy_batch_updates_only_linked_move_references(self):
        quant, receipt, later = self._historical_fixture()
        other_quant, other_receipt, other_later = self._historical_fixture()
        quants = quant | other_quant
        template = self._template(quants)
        data = self._edit_file(template, {quant.id: {5: 1800}, other_quant.id: {5: 2105}})
        batch = self.batches._preview_upload(data, 'November.xlsx', 'historical', '2024-11-30')
        batch.action_review_valuation()
        batch.action_apply_historical()
        moves = batch.move_ids
        self.assertEqual(len(moves), 2)
        legacy_ref = 'Historical count fixture (original batch token)'
        internal(moves).write({'inventory_name': legacy_ref, 'tha_packaging_adjustment_token': False})
        internal(batch).write({'adjustment_reference': False, 'adjustment_reference_history': False})
        later.inventory_name = legacy_ref
        move_fields = ['quantity', 'product_uom_qty', 'date', 'state', 'value', 'account_move_id']
        line_fields = ['quantity', 'date', 'state', 'move_id']
        before_moves = moves.read(move_fields)
        before_lines = moves.move_line_ids.read(line_fields)
        audit_before = batch.read(['imported_at', 'imported_by', 'valuation_signature', 'state'])
        quant_before = quants.mapped('quantity')
        stock_move_count = self.env['stock.move'].search_count([])
        journal_count = self.env['account.move'].search_count([])
        value_count = self.env['product.value'].search_count([])
        manager = self.env['res.users'].create({
            'name': 'Adjustment Reference Manager', 'login': 'adjustment.reference.manager',
            'group_ids': [Command.set([self.env.ref('stock.group_stock_manager').id])],
        })
        clerk = self.env['res.users'].create({
            'name': 'Adjustment Reference Clerk', 'login': 'adjustment.reference.clerk',
            'group_ids': [Command.set([self.env.ref('stock.group_stock_user').id])],
        })
        with self.assertRaises(AccessError):
            batch.with_user(clerk).write({'adjustment_reference': 'Unauthorized'})
        with patch.object(type(quants), 'action_apply_inventory', side_effect=AssertionError('Adjustment rerun')):
            batch.with_user(manager).write({'adjustment_reference': 'Nov Closing'})
            batch.with_user(manager).write({'adjustment_reference': 'Nov Closing'})

        self.assertEqual(batch.move_ids, moves)
        self.assertEqual(moves.mapped('reference'), ['Nov Closing', 'Nov Closing'])
        self.assertEqual(set(moves.move_line_ids.mapped('reference')), {'Nov Closing'})
        self.assertEqual(later.inventory_name, legacy_ref)
        self.assertEqual(moves.read(move_fields), before_moves)
        self.assertEqual(moves.move_line_ids.read(line_fields), before_lines)
        self.assertEqual(quants.mapped('quantity'), quant_before)
        self.assertEqual(batch.read(['imported_at', 'imported_by', 'valuation_signature', 'state']), audit_before)
        self.assertEqual(self.env['stock.move'].search_count([]), stock_move_count)
        self.assertEqual(self.env['account.move'].search_count([]), journal_count)
        self.assertEqual(self.env['product.value'].search_count([]), value_count)
        self.assertEqual(len(batch.adjustment_reference_history), 1)
        self.assertEqual(batch.adjustment_reference_history[0]['previous_move_references'], [legacy_ref])
        self.assertEqual(batch.adjustment_reference_history[0]['user_id'], manager.id)

    def test_historical_albumin_preview_apply_and_audit(self):
        quant, receipt, later = self._historical_fixture()
        move_count = self.env['stock.move'].search_count([])
        batch = self._historical_preview(quant, 1200)
        line = batch.line_ids.ensure_one()
        self.assertEqual(batch.cutoff_timezone, 'Asia/Yangon')
        self.assertEqual(batch.cutoff, datetime(2024, 10, 31, 17, 30))
        self.assertEqual((line.cutoff_on_hand, line.new_count, line.historical_adjustment,
                          line.on_hand, line.projected_on_hand), (1500, 1200, -300, 2100, 1800))
        self.assertFalse(quant.inventory_quantity_set)
        self.assertEqual(self.env['stock.move'].search_count([]), move_count)
        with self.assertRaises(UserError):
            batch.action_confirm()
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 1800)
        self.assertFalse(quant.inventory_quantity_set)
        self.assertEqual(batch.state, 'applied')
        move = batch.move_ids.ensure_one()
        self.assertEqual(move.quantity, 300)
        self.assertEqual(move.location_id, self.location)
        self.assertEqual(move.date, batch.cutoff - timedelta(seconds=1))
        self.assertEqual(move.move_line_ids.date, move.date)
        self.assertEqual(later.date, batch.cutoff)
        if 'report.bi_inventory_valuation_reports.sales_daybook_template' in self.env:
            report = self.env['report.bi_inventory_valuation_reports.sales_daybook_template'].with_context(tz='Asia/Yangon')
            data = {
                'start_date': '2024-10-01', 'end_date': batch.count_date,
                'location_id': self.location, 'company_id': self.env.company.id,
                'filter_by': 'product', 'product_ids': quant.product_id,
            }
            closing = report._get_lines(data)
            self.assertEqual(len(closing), 1)
            self.assertEqual((closing[0]['incoming'], closing[0]['outgoing'], closing[0]['net_on_hand']),
                             (1500, -300, 1200))
        with self.assertRaises(UserError):
            batch.action_apply_historical()

    def test_historical_average_cost_and_fifo_guard(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, _, _ = self._historical_fixture(cost_method='average')
        batch = self._historical_preview(quant, 1200)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 1800)
        self.assertEqual(batch.move_ids.value, 300 * 276)
        fifo_quant, _, _ = self._historical_fixture(cost_method='fifo')
        fifo_batch = self._historical_preview(fifo_quant, 1200)
        with self.assertRaisesRegex(UserError, 'costing configuration is unsupported'):
            fifo_batch.action_apply_historical()
        self.assertEqual(fifo_batch.state, 'preview')
        self.assertEqual(fifo_quant.quantity, 2100)
        self.assertFalse(fifo_quant.inventory_quantity_set)

    def test_historical_average_cost_addition_preserves_later_receipt_value(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        self.env['product.value'].create([
            {'move_id': move.id, 'value': value, 'date': move.date, 'company_id': self.env.company.id}
            for move, value in ((receipt, 1500 * 276), (later, 600 * 277))
        ])
        batch = self._historical_preview(quant, 1510)
        self.assertEqual(batch.line_ids.historical_adjustment, 10)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 2110)
        self.assertEqual(batch.move_ids.value, 10 * 276)
        self.assertEqual(later.value, 600 * 277)
        self.assertAlmostEqual(quant.product_id._run_avco(at_date=batch.move_ids.date)[1], 1510 * 276)
        self.assertAlmostEqual(quant.product_id._run_avco()[1], 1510 * 276 + 600 * 277)

    def test_historical_avco_decrease_reconciles_stored_and_dated_replay(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        product = quant.product_id
        self.env['product.value'].create([
            {'move_id': move.id, 'value': value, 'date': move.date, 'company_id': self.env.company.id}
            for move, value in ((receipt, 1500 * 276), (later, 600 * 277))
        ])
        receipt.value = 1500 * 300
        later.value = 600 * 280
        batch = self._historical_preview(quant, 1430)
        line = batch.line_ids
        reporting_at = line.valuation_reporting_at
        self.assertEqual(reporting_at, datetime(2024, 11, 30, 17, 29, 59))
        self.assertEqual(line.valuation_projected_current, 1430 * 276 + 600 * 277)
        self.assertEqual(line.valuation_projected_operational, 1430 * 300 + 600 * 280)
        signature = batch.valuation_signature
        later_date = later.date
        model = type(product)
        native_replay = model._run_avco

        for mismatch_at in (reporting_at, None):
            def mismatched_replay(record, *args, **kwargs):
                cost, value = native_replay(record, *args, **kwargs)
                if record == product and kwargs.get('at_date') == mismatch_at and quant.quantity == 2030:
                    value += 1
                return cost, value

            with patch.object(model, '_run_avco', mismatched_replay):
                with self.assertRaisesRegex(UserError, 'did not reconcile'):
                    batch.action_apply_historical()
            self.assertEqual(batch.state, 'preview')
            self.assertFalse(batch.move_ids)
            self.assertFalse(quant.inventory_quantity_set)
            self.assertEqual(quant.quantity, 2100)
            self.assertEqual(batch.valuation_signature, signature)

        batch.action_apply_historical()
        self.assertEqual(batch.state, 'applied')
        self.assertEqual(batch.move_ids.date, batch.cutoff - timedelta(seconds=1))
        self.assertEqual(batch.move_ids.value, 70 * 276)
        self.assertAlmostEqual(product._run_avco(at_date=batch.move_ids.date)[1], 1430 * 276)
        self.assertAlmostEqual(product._run_avco(at_date=reporting_at)[1], 1430 * 276 + 600 * 277)
        self.assertAlmostEqual(product._run_avco()[1], 1430 * 300 + 600 * 280)
        self.assertEqual(quant.quantity, 2030)
        self.assertEqual(receipt.value, 1500 * 300)
        self.assertEqual((later.date, later.value), (later_date, 600 * 280))

    def test_historical_avco_addition_clears_negative_cutoff(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        product = quant.product_id
        customer = self.env.ref('stock.stock_location_customers')
        self._done_count_move(product, self.location, customer, 1600, receipt.date)
        self.env['product.value'].create([
            {'move_id': move.id, 'value': value, 'date': move.date, 'company_id': self.env.company.id}
            for move, value in ((receipt, 1500 * 276), (later, 600 * 277))
        ])
        batch = self._historical_preview(quant, 500)
        self.assertEqual(batch.line_ids.cutoff_on_hand, -100)
        self.assertEqual(batch.line_ids.historical_adjustment, 600)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 1100)
        self.assertEqual(batch.move_ids.value, 600 * 276)
        self.assertEqual(later.value, 600 * 277)
        self.assertAlmostEqual(product._run_avco(at_date=batch.move_ids.date)[1], 500 * 276)
        self.assertAlmostEqual(product._run_avco()[1], 500 * 276 + 600 * 277)

    def test_historical_zero_balance_requires_evidence_and_preserves_later_receipt(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        self.env.company.partner_id.tz = 'Asia/Yangon'
        category = self.env['product.category'].create({
            'name': 'Empty cutoff AVCO', 'property_cost_method': 'average',
        })
        product = self.env['product.product'].create({
            'name': 'No dated cutoff evidence', 'is_storable': True, 'uom_id': self.unit.id,
            'categ_id': category.id,
        })
        supplier = self.env.ref('stock.stock_location_suppliers')
        later = self._done_count_move(product, supplier, self.location, 2100, datetime(2024, 11, 1))
        self.env['product.value'].create({
            'move_id': later.id, 'value': 600 * 277, 'date': later.date, 'company_id': self.env.company.id,
        })
        quant = self.env['stock.quant'].search([
            ('product_id', '=', product.id), ('location_id', '=', self.location.id),
        ])
        before = self.env['stock.move'].search_count([])
        batch = self._historical_preview(quant, 2)
        line = batch.line_ids.ensure_one()
        self.assertIn('No reliable cutoff cost', line.valuation_blocker or str(line.read(['valuation_cutoff_qty', 'valuation_cost_source'])))
        self.assertEqual(self.env['stock.move'].search_count([]), before)
        self.assertFalse(quant.inventory_quantity_set)
        line.write({'approved_cutoff_cost': 275, 'approved_cost_reference': 'October valuation memo'})
        with self.assertRaisesRegex(UserError, 'Run Review Valuation'):
            batch.action_apply_historical()
        batch.action_review_valuation()
        self.assertFalse(line.valuation_blocker)
        self.assertEqual(line.valuation_projected_cutoff, 550)
        batch.action_apply_historical()
        self.assertEqual(batch.move_ids.value, 550)
        self.assertEqual(later.value, 600 * 277)
        self.assertEqual(quant.quantity, 2102)

    def test_historical_zero_cost_balance_uses_dated_receipt(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        self.env['product.value'].create([
            {'move_id': move.id, 'value': 0, 'date': move.date, 'company_id': self.env.company.id}
            for move in (receipt, later)
        ])
        batch = self._historical_preview(quant, 1501)
        line = batch.line_ids
        self.assertFalse(line.valuation_blocker)
        self.assertIn('Zero-valued supplier receipt', line.valuation_cost_source)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 2101)
        self.assertEqual(batch.move_ids.value, 0)

    def test_historical_negative_to_zero(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        customer = self.env.ref('stock.stock_location_customers')
        self._done_count_move(quant.product_id, self.location, customer, 1600, receipt.date)
        self.env['product.value'].create([
            {'move_id': move.id, 'value': value, 'date': move.date, 'company_id': self.env.company.id}
            for move, value in ((receipt, 1500 * 276), (later, 600 * 277))
        ])
        batch = self._historical_preview(quant, 0)
        self.assertEqual(batch.line_ids.valuation_cutoff_qty, -100)
        self.assertEqual(batch.line_ids.valuation_projected_cutoff, 0)
        batch.action_apply_historical()
        self.assertEqual(batch.move_ids.value, 100 * 276)
        self.assertEqual(quant.quantity, 600)
        self.assertEqual(later.value, 600 * 277)

    def test_historical_avco_decrease_with_later_different_cost(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        self.env['product.value'].create([
            {'move_id': move.id, 'value': value, 'date': move.date, 'company_id': self.env.company.id}
            for move, value in ((receipt, 1500 * 276), (later, 600 * 277))
        ])
        batch = self._historical_preview(quant, 1430)
        line = batch.line_ids
        self.assertFalse(line.valuation_blocker)
        self.assertEqual(line.valuation_projected_cutoff, 1430 * 276)
        batch.action_apply_historical()
        self.assertEqual(batch.move_ids.value, 70 * 276)
        self.assertEqual(later.value, 600 * 277)
        self.assertEqual(quant.quantity, 2030)

    def test_historical_review_flags_inconsistent_signs_and_later_outgoing_value(self):
        if 'cost_method' not in self.env['product.product']._fields:
            self.skipTest('Stock accounting is required for costing tests.')
        quant, receipt, later = self._historical_fixture(cost_method='average')
        model = type(quant.product_id)
        with patch.object(model, '_run_avco', return_value=(-25, 37500)):
            inconsistent = self._historical_preview(quant, 1450)
            self.assertIn('quantity and valuation disagree', inconsistent.line_ids.valuation_blocker)

        self.env['product.value'].create([
            {'move_id': move.id, 'value': value, 'date': move.date, 'company_id': self.env.company.id}
            for move, value in ((receipt, 1500 * 276), (later, 600 * 277))
        ])
        customer = self.env.ref('stock.stock_location_customers')
        outgoing = self._done_count_move(quant.product_id, self.location, customer, 100, later.date + timedelta(days=1))
        value = outgoing.value
        blocked = self._historical_preview(quant, 1000)
        self.assertIn('would require a cost or journal correction', blocked.line_ids.valuation_blocker)
        with self.assertRaisesRegex(UserError, 'cost or journal correction'):
            blocked.action_apply_historical()
        self.assertEqual(outgoing.value, value)
        self.assertEqual(quant.quantity, 2000)

    def test_historical_stale_cutoff_and_current_balance(self):
        quant, receipt, later = self._historical_fixture()
        batch = self._historical_preview(quant, 1200)
        later.date = receipt.date
        with self.assertRaisesRegex(UserError, 'historical on-hand changed'):
            batch.action_apply_historical()
        later.date = batch.cutoff
        destination = self.location.copy({'name': 'Later transfer'})
        self._done_count_move(quant.product_id, self.location, destination, 100, batch.cutoff)
        with self.assertRaisesRegex(UserError, 'on-hand quantity changed'):
            batch.action_apply_historical()

    def test_historical_pending_count_and_locked_period(self):
        quant, _, _ = self._historical_fixture()
        quant.write({'inventory_quantity': 50, 'inventory_quantity_set': True})
        batch = self._historical_preview(quant, 0)
        self.assertEqual(len(batch.line_ids), 1)
        self.assertEqual(batch.line_ids.new_count, 0)
        with self.assertRaisesRegex(UserError, 'pending physical count'):
            batch.action_apply_historical()
        quant.action_clear_inventory_quantity()
        if 'fiscalyear_lock_date' in self.env.company._fields:
            batch = self._historical_preview(quant, 0)
            self.env.company.fiscalyear_lock_date = batch.count_date
            with self.assertRaisesRegex(UserError, 'closed accounting period'):
                batch.action_apply_historical()

    def test_historical_negative_balance_and_later_transfer(self):
        quant, receipt, later = self._historical_fixture()
        customer = self.env.ref('stock.stock_location_customers')
        self._done_count_move(quant.product_id, self.location, customer, 1600, receipt.date)
        destination = self.location.copy({'name': 'Later transfer'})
        self._done_count_move(quant.product_id, self.location, destination, 100, later.date)
        batch = self._historical_preview(quant, 0)
        self.assertEqual(batch.line_ids.cutoff_on_hand, -100)
        self.assertEqual(batch.line_ids.historical_adjustment, 100)
        batch.action_apply_historical()
        self.assertEqual(quant.quantity, 500)
        self.assertEqual(batch.move_ids.location_dest_id, self.location)
        self.assertEqual(batch.move_ids.quantity, 100)

    def test_mixed_counts_update_existing_without_moves(self):
        template = self._template()
        before_quants = self.env['stock.quant'].search_count([])
        before_moves = self.env['stock.move'].search_count([])
        before_valuation = self.env['account.move'].search_count([]) if 'account.move' in self.env else None
        quantities = self.quants.mapped('quantity')
        batch = self._preview(template, {
            self.quants[0].id: {5: 100, 7: 3, 9: 2},
            self.quants[1].id: {5: 0, 7: 1, 9: 2},
        })
        self.assertEqual(batch.line_ids.mapped('new_count'), [3350, 2250])
        self.assertEqual(self.quants.mapped('inventory_quantity'), [0, 0])
        batch.action_confirm()
        self.assertEqual(self.quants.mapped('inventory_quantity'), [3350, 2250])
        self.assertEqual(self.quants.mapped('quantity'), quantities)
        self.assertTrue(all(self.quants.mapped('inventory_quantity_set')))
        self.assertEqual(self.env['stock.quant'].search_count([]), before_quants)
        self.assertEqual(self.env['stock.move'].search_count([]), before_moves)
        if before_valuation is not None:
            self.assertEqual(self.env['account.move'].search_count([]), before_valuation)
        self.assertEqual(batch.state, 'done')
        self.assertTrue(batch.file_data)
        self.assertEqual(batch.imported_by, self.env.user)
        with self.assertRaises(UserError):
            batch.action_confirm()
        second = self._preview(template, {self.quants[0].id: {5: 100, 7: 3, 9: 2}})
        second.action_confirm()
        self.assertEqual(self.quants[0].inventory_quantity, 3350)

    def test_zero_blank_and_omitted_rows(self):
        self.quants.write({'inventory_quantity': 15, 'inventory_quantity_set': True})
        template = self._template()
        batch = self._preview(template, {self.quants[0].id: {5: 0}})
        self.assertEqual(len(batch.line_ids), 1)
        batch.action_confirm()
        self.assertEqual(self.quants.mapped('inventory_quantity'), [0, 15])
        with self.assertRaisesRegex(UserError, 'No counts'):
            self._preview(template)

    def test_invalid_quantities_and_unused_slots(self):
        plain = self.env['product.product'].create({'name': 'Plain count', 'is_storable': True, 'uom_id': self.unit.id})
        quant = self.env['stock.quant'].create({'product_id': plain.id, 'location_id': self.location.id})
        template = self._template(self.quants | quant)
        book = openpyxl.load_workbook(io.BytesIO(base64.b64decode(template.file_data)))
        gray_row = next(index for index, row in enumerate(template.snapshot['rows'].values(), 2)
                        if row['identity']['quant_id'] == quant.id)
        self.assertFalse(book['Counts'].cell(gray_row, 7).protection.locked)
        book.close()
        for value in (-1, 'two', True, '=1+1'):
            with self.subTest(value=value), self.assertRaises(UserError):
                self._preview(template, {self.quants[0].id: {5: value}})
        with self.assertRaisesRegex(UserError, 'No counts'):
            self._preview(template, {quant.id: {7: 0}})
        for value in (99, 'pasted text', '=1+1', -5):
            batch = self._preview(template, {quant.id: {5: 3, 7: value}})
            self.assertEqual(batch.line_ids.new_count, 3)
        with self.assertRaisesRegex(UserError, 'too large'):
            self._preview(template, {self.quants[0].id: {7: 1e308, 9: 1e308}})

    def test_modified_identities_headers_and_duplicate_rows(self):
        template = self._template()
        for column in (13, 14, 15, 16, 17, 18, 19, 20, 21):
            with self.subTest(column=column), self.assertRaises(UserError):
                self._preview(template, {self.quants[0].id: {5: 1}},
                              lambda book, col=column: book['Counts'].cell(2, col, 'Changed'))
        for column in (1, 2, 3, 4, 6, 8, 10, 11, 12):
            batch = self._preview(template, {self.quants[0].id: {5: 1}},
                                  lambda book, col=column: book['Counts'].cell(2, col, 'Pasted label'))
            self.assertEqual(batch.line_ids.new_count, 1)
            self.assertEqual(batch.line_ids.quant_id, self.quants[0])
        def duplicate(book):
            sheet = book['Counts']
            sheet.append([cell.value for cell in sheet[2]])
        with self.assertRaisesRegex(UserError, 'more than once'):
            self._preview(template, {self.quants[0].id: {5: 1}}, duplicate)
        with self.assertRaisesRegex(UserError, 'headers'):
            self._preview(template, {self.quants[0].id: {5: 1}}, lambda book: book['Counts'].cell(1, 1, 'Changed'))
        with self.assertRaises(UserError):
            self.batches._preview_upload(b'not an xlsx', 'Counts.xlsx')

    def test_packaging_conversion_changes_at_upload_and_confirmation(self):
        template = self._template()
        batch = self._preview(template, {self.quants[0].id: {9: 2}})
        # Changing an ancestor changes the box conversion as well.
        self.bottle.relative_factor = 200
        with self.assertRaisesRegex(UserError, 'conversion changed'):
            self._preview(template, {self.quants[0].id: {9: 2}})
        with self.assertRaisesRegex(UserError, 'conversion changed'):
            batch.action_confirm()
        self.assertEqual(self.quants[0].inventory_quantity, 0)

    def test_export_lists_all_products_with_invalid_packaging(self):
        unrelated = self.env['uom.uom'].create({'name': 'Unrelated packaging'})
        (self.coke | self.sprite).write({'uom_ids': [Command.link(unrelated.id)]})
        extra_quant = self.env['stock.quant'].create({
            'product_id': self.coke.id,
            'location_id': self.location.copy({'name': 'Other invalid packaging location'}).id,
        })
        before_templates = self.templates.search_count([])
        with self.assertRaises(UserError) as caught:
            self._template(self.quants | extra_quant)
        message = str(caught.exception)
        self.assertIn('same reference unit', message)
        for product in self.coke | self.sprite:
            self.assertEqual(message.count('Product: %s' % product.display_name), 1)
            self.assertIn(product.default_code, message)
        self.assertIn('Packaging: %s' % unrelated.display_name, message)
        self.assertIn('Inventory unit: %s' % self.unit.display_name, message)
        self.assertEqual(self.templates.search_count([]), before_templates)

    def test_mismatched_packaging_error_identifies_product_on_upload_and_confirmation(self):
        template = self._template()
        edits = {self.quants[0].id: {9: 2}}
        batch = self._preview(template, edits)
        self.box.relative_uom_id = self.env['uom.uom'].create({'name': 'Other reference unit'})
        for action in (lambda: self._preview(template, edits), batch.action_confirm):
            with self.assertRaises(UserError) as caught:
                action()
            message = str(caught.exception)
            self.assertIn('same reference unit', message)
            self.assertIn('Product: %s' % self.coke.display_name, message)
            self.assertIn('Packaging: %s' % self.box.display_name, message)
            self.assertIn('Inventory unit: %s' % self.unit.display_name, message)
        self.assertEqual(self.quants[0].inventory_quantity, 0)
        self.assertEqual(batch.state, 'preview')

    def test_packaging_removed_and_new_choices_refresh(self):
        template = self._template()
        self.coke.uom_ids = self.bottle
        with self.assertRaisesRegex(UserError, 'removed'):
            self._preview(template, {self.quants[0].id: {9: 1}})
        batch = self._preview(template, {self.quants[0].id: {5: 10}})
        batch.action_confirm()  # An unused removed slot does not prevent a loose count.
        fresh = self._template()
        self.assertEqual(len(next(row for row in fresh.snapshot['rows'].values() if row['identity']['quant_id'] == self.quants[0].id)['slots']), 1)

    def test_changed_counts_after_preview_and_atomic_validation(self):
        template = self._template()
        batch = self._preview(template, {quant.id: {5: 10} for quant in self.quants})
        self.quants[1].inventory_quantity = 20
        with self.assertRaisesRegex(UserError, 'after the preview'):
            batch.action_confirm()
        self.assertEqual(self.quants[0].inventory_quantity, 0)
        self.assertEqual(batch.state, 'preview')

    def test_missing_quant_changed_dimension_and_inventory_precision(self):
        template = self._template()
        self.quants[0].unlink()
        with self.assertRaisesRegex(UserError, 'no longer exists'):
            self._preview(template, {self.quants[0].id: {5: 1}})
        template = self._template(self.quants[1])
        self.unit.rounding = 0.1
        with self.assertRaisesRegex(UserError, 'precision changed'):
            self._preview(template, {self.quants[1].id: {5: 1}})

    def test_round_after_sum_and_label_rename(self):
        template = self._template()
        self.bottle.name = 'Renamed Bottle'
        batch = self._preview(template, {self.quants[0].id: {5: 0.004, 7: 0.000016}})
        self.assertEqual(batch.line_ids.new_count, 0.01)
        batch.action_confirm()

    def test_lots_packages_owners_locations_and_serials(self):
        self.coke.tracking = 'lot'
        lot1, lot2 = self.env['stock.lot'].create([
            {'name': 'Count Lot A', 'product_id': self.coke.id, 'company_id': self.env.company.id},
            {'name': 'Count Lot B', 'product_id': self.coke.id, 'company_id': self.env.company.id},
        ])
        package = self.env['stock.package'].create({'name': 'Count Stock Package'})
        owner = self.env['res.partner'].create({'name': 'Count Owner'})
        other_location = self.location.copy({'name': 'Other Count Location'})
        quants = self.env['stock.quant'].create([
            {'product_id': self.coke.id, 'location_id': self.location.id, 'lot_id': lot1.id,
             'package_id': package.id, 'owner_id': owner.id, 'quantity': 3},
            {'product_id': self.coke.id, 'location_id': other_location.id, 'lot_id': lot2.id, 'quantity': 4},
        ])
        batch = self._preview(self._template(quants), {q.id: {5: 2} for q in quants})
        batch.action_confirm()
        self.assertEqual(quants.mapped('inventory_quantity'), [2, 2])
        self.assertEqual(quants.mapped('quantity'), [3, 4])
        self.assertEqual(quants[0].package_id, package)
        self.assertEqual(quants[0].owner_id, owner)
        with self.assertRaisesRegex(UserError, 'requires an existing lot'):
            self._preview(self._template(self.quants[0]), {self.quants[0].id: {5: 1}})
        self.sprite.tracking = 'serial'
        serial = self.env['stock.lot'].create({'name': 'Count Serial', 'product_id': self.sprite.id, 'company_id': self.env.company.id})
        serial_quant = self.env['stock.quant'].create({'product_id': self.sprite.id, 'location_id': self.location.id, 'lot_id': serial.id})
        serial_template = self._template(serial_quant)
        with self.assertRaisesRegex(UserError, 'zero or one'):
            self._preview(serial_template, {serial_quant.id: {7: 1}})
        self._preview(serial_template, {serial_quant.id: {5: 1}}).action_confirm()

    def test_workbook_protection_and_formula_free_layout(self):
        template = self._template()
        book = openpyxl.load_workbook(io.BytesIO(base64.b64decode(template.file_data)))
        sheet = book['Counts']
        self.assertEqual(sheet.max_row, 3)
        self.assertEqual(sheet.max_column, 21)
        self.assertTrue(sheet.protection.sheet)
        self.assertFalse(sheet.protection.formatRows)
        self.assertFalse(sheet.protection.formatColumns)
        self.assertFalse(sheet['E2'].protection.locked)
        self.assertFalse(sheet['B2'].protection.locked)
        self.assertFalse(sheet.column_dimensions['A'].protection.locked)
        self.assertTrue(all(not cell.protection.locked for row in sheet.iter_rows(max_col=12) for cell in row))
        self.assertTrue(all(cell.protection.locked for row in sheet.iter_rows(min_col=13) for cell in row))
        self.assertEqual([sheet.cell(1, column).value for column in range(1, 13)], [
            'Internal Reference', 'Product', 'Location', 'Inventory Unit', 'Loose Count',
            'Packaging 1', 'Count 1', 'Packaging 2', 'Count 2',
            'Lot / Serial', 'Stock Package', 'Owner',
        ])
        self.assertEqual(book['_InventoryMetadata'].sheet_state, 'veryHidden')
        self.assertFalse(any(cell.data_type == 'f' for row in sheet for cell in row))
        self.assertTrue(sheet.column_dimensions['M'].hidden)
        self.assertIn('contains 250 Count ml', sheet['F2'].value)
        book.close()

    def test_audit_records_cannot_be_forged_by_rpc(self):
        template = self._template().with_context(_tha_packaging_operation=True)
        with self.assertRaises(AccessError):
            template.write({'snapshot': {}})
        with self.assertRaises(AccessError):
            self.templates.with_context(_tha_packaging_operation=True).create({
                'name': 'Fake', 'token': 'fake', 'company_id': self.env.company.id, 'snapshot': {},
            })
        batch = self._preview(template, {self.quants[0].id: {5: 1}}).with_context(_tha_packaging_operation=None)
        with self.assertRaises(AccessError):
            batch.line_ids.write({'new_count': 999})

    def test_cross_company_template(self):
        template = self._template()
        data = self._edit_file(template, {self.quants[0].id: {5: 1}})
        company = self.env['res.company'].create({'name': 'Packaging Count Other Company'})
        with self.assertRaises(UserError):
            self.batches.with_company(company)._preview_upload(data, 'Counts.xlsx')

    def test_upload_wizard_and_physical_inventory_actions(self):
        download = self.quants.tha_action_download_packaging_counts()
        self.assertEqual(download['res_model'], 'tha.inventory.count.download')
        action = self.env['stock.quant'].tha_action_upload_packaging_counts()
        self.assertEqual(action['res_model'], 'tha.inventory.count.upload')
        # List buttons pass selected IDs, including an empty list, through RPC.
        for selected_ids in ([], self.quants.ids):
            rpc_action = call_kw(self.env['stock.quant'], 'tha_action_upload_packaging_counts',
                                 [selected_ids], {})
            self.assertEqual(rpc_action['res_model'], 'tha.inventory.count.upload')
            self.assertEqual(rpc_action['target'], 'new')
        template = self._template()
        wizard = self.env['tha.inventory.count.upload'].create({
            'file_data': base64.b64encode(self._edit_file(template, {self.quants[0].id: {5: 5}})),
            'filename': 'Counts.xlsx',
        })
        preview = wizard.action_preview()
        batch = self.batches.browse(preview['res_id'])
        self.assertEqual(batch.line_ids.new_count, 5)
        self.assertEqual(batch.action_view_inventory()['domain'], [('id', 'in', [self.quants[0].id])])

    def test_stock_user_cannot_update_counts_with_packaging_actions(self):
        user = self.env['res.users'].create({
            'name': 'Packaging Count Stock User', 'login': 'packaging_count_stock_user',
            'group_ids': [Command.set([self.env.ref('stock.group_stock_user').id])],
            'company_id': self.env.company.id, 'company_ids': [Command.set([self.env.company.id])],
        })
        with self.assertRaises(AccessError):
            self.quants.with_user(user).tha_action_download_packaging_counts()
        with self.assertRaises(AccessError):
            self.env['stock.quant'].with_user(user).tha_action_upload_packaging_counts()

    def test_dimension_changed_after_export(self):
        template = self._template()
        self.quants[0].location_id = self.location.copy({'name': 'Changed Count Location'})
        with self.assertRaisesRegex(UserError, 'changed product, location'):
            self._preview(template, {self.quants[0].id: {5: 1}})

    def test_950_products_scale_and_new_product_export(self):
        products = self.env['product.product'].create([
            {'name': 'Count Product %04d' % index, 'default_code': 'COUNT-%04d' % index,
             'is_storable': True, 'uom_id': self.unit.id,
             'uom_ids': [Command.set([self.bottle.id, self.box.id] if index % 2 else [])]}
            for index in range(950)
        ])
        quants = self.env['stock.quant'].create([
            {'product_id': product.id, 'location_id': self.location.id, 'quantity': 5} for product in products
        ])
        template = self._template(quants)
        self.assertEqual(len(template.snapshot['rows']), 950)
        self.assertEqual(template.snapshot['max_slots'], 2)
        data = self._edit_file(template, {quant.id: {5: 2} for quant in quants})
        count_before = self.env['stock.quant'].search_count([])
        batch = self.batches._preview_upload(data, '950 Products.xlsx')
        self.assertEqual(len(batch.line_ids), 950)
        batch.action_confirm()
        self.assertEqual(set(quants.mapped('inventory_quantity')), {2})
        self.assertEqual(set(quants.mapped('quantity')), {5})
        self.assertEqual(self.env['stock.quant'].search_count([]), count_before)
        new_product = self.env['product.product'].create({'name': 'New Count Product', 'is_storable': True, 'uom_id': self.unit.id})
        new_quant = self.env['stock.quant'].create({'product_id': new_product.id, 'location_id': self.location.id})
        fresh = self._template(quants | new_quant)
        self.assertIn(new_quant.id, [row['identity']['quant_id'] for row in fresh.snapshot['rows'].values()])

    def _location_template(self, location, products=None, all_products=True):
        from unittest.mock import patch
        product_model = type(self.env['product.product'])
        original_search = product_model.search
        eligible = self.quants.product_id | (products or self.env['product.product'])
        def product_search(records, domain, *args, **kwargs):
            return original_search(records, domain + [('id', 'in', eligible.ids)], *args, **kwargs)
        with patch.object(product_model, 'search', product_search):
            return self.templates._export_locations(location, all_products=all_products)

    def test_missing_product_roundtrip_and_race(self):
        product = self.env['product.product'].create({'name': 'New count product', 'is_storable': True})
        before = self.env['stock.quant'].search_count([])
        moves = self.env['stock.move'].search_count([])
        template = self._location_template(self.location, product)
        self.assertEqual(self.env['stock.quant'].search_count([]), before)
        batch = self._preview(template, {0: {5: 0}})
        self.assertTrue(batch.line_ids)
        self.assertTrue(all(batch.line_ids.mapped('is_new')))
        self.assertEqual(self.env['stock.quant'].search_count([]), before)
        batch.action_confirm()
        self.assertTrue(all(batch.line_ids.mapped('quant_id')))
        self.assertTrue(all(batch.line_ids.quant_id.mapped('inventory_quantity_set')))
        self.assertFalse(any(batch.line_ids.quant_id.mapped('quantity')))
        self.assertEqual(self.env['stock.move'].search_count([]), moves)
        repeated = self._preview(template, {0: {5: 2}})
        self.assertFalse(any(repeated.line_ids.mapped('is_new')))
        repeated.action_confirm()
        fresh = self.env['product.product'].create({'name': 'Race count product', 'is_storable': True})
        template = self._location_template(self.location, fresh)
        pending = self._preview(template, {0: {5: 1}})
        self.env['stock.quant'].create({'product_id': fresh.id, 'location_id': self.location.id})
        with self.assertRaisesRegex(UserError, 'appeared after preview'):
            pending.action_confirm()

    def test_location_wizard_and_legacy_template(self):
        wizard = self.env['tha.inventory.count.download'].create({'quant_ids': [Command.set(self.quants.ids)]})
        self.assertEqual(wizard.selected_count, 2)
        self.assertEqual(wizard.action_download()['type'], 'ir.actions.act_url')
        template = self._template()
        snapshot = dict(template.snapshot)
        snapshot['version'] = 1
        snapshot['rows'] = {str(row['identity']['quant_id']): {k: v for k, v in row.items() if k != 'row_id'}
                            for row in snapshot['rows'].values()}
        from ..models.common import internal
        internal(template).write({'snapshot': snapshot})
        internal(template).write({'file_data': base64.b64encode(template._workbook())})
        self._preview(template, {self.quants[0].id: {5: 3}}).action_confirm()
        self.assertEqual(self.quants[0].inventory_quantity, 3)

    def test_location_scope_tracking_limits_and_empty_selection(self):
        from unittest.mock import patch
        from ..models import count_template
        product = self.env['product.product'].create({'name': 'Scope new product', 'is_storable': True})
        tracked = product.copy({'name': 'Scope tracked', 'tracking': 'lot'})
        other = self.location.copy({'name': 'Scope second location'})
        template = self._location_template(self.location, product | tracked)
        identities = [row['identity'] for row in template.snapshot['rows'].values()]
        self.assertTrue(all(row['location_id'] == self.location.id for row in identities))
        self.assertIn(product.id, [row['product_id'] for row in identities])
        self.assertNotIn(tracked.id, [row['product_id'] for row in identities])
        with patch.object(count_template, 'MAX_ROWS', 1):
            with self.assertRaisesRegex(UserError, 'narrower'):
                self._location_template(self.location, product)
        action = call_kw(self.env['stock.quant'], 'tha_action_download_packaging_counts', [[]], {})
        self.assertEqual(action['res_model'], 'tha.inventory.count.download')
        # Limit the all-location fixture without changing the domain under test.
        location_model = type(self.env['stock.location'])
        original_search = location_model.search
        def locations_search(records, domain, *args, **kwargs):
            return original_search(records, domain + [('id', 'in', (self.location | other).ids)], *args, **kwargs)
        with patch.object(location_model, 'search', locations_search):
            all_locations = self._location_template(self.env['stock.location'], product | tracked)
        new_rows = [row['identity'] for row in all_locations.snapshot['rows'].values()
                    if row['identity']['product_id'] == product.id]
        self.assertEqual({row['location_id'] for row in new_rows}, {self.location.id, other.id})

    def test_download_multiple_location_pills(self):
        from unittest.mock import patch
        other = self.location.copy({'name': 'Multi location'})
        locations = self.location | other
        wizard = self.env['tha.inventory.count.download'].create({
            'location_ids': [Command.set(locations.ids)]})
        model = type(self.templates)
        with patch.object(model, '_export_locations', autospec=True) as mocked:
            mocked.return_value = self._template()
            self.assertEqual(wizard.action_download()['type'], 'ir.actions.act_url')
            self.assertEqual(mocked.call_args.args[1], locations)

    def test_all_products_ten_products_two_locations(self):
        from unittest.mock import patch
        main = self.location.copy({'name': 'All products Main'})
        sub = self.location.copy({'name': 'All products Sub'})
        products = self.env['product.product'].create([
            {'name': 'All product %s' % index, 'is_storable': True} for index in range(10)])
        existing = self.env['stock.quant'].create([
            {'product_id': product.id, 'location_id': main.id, 'quantity': 1}
            for product in products[:3]] + [
            {'product_id': product.id, 'location_id': sub.id, 'quantity': 1}
            for product in products[3:8]])
        model = type(self.env['product.product'])
        original = model.search
        def search(records, domain, *args, **kwargs):
            return original(records, domain + [('id', 'in', products.ids)], *args, **kwargs)
        with patch.object(model, 'search', search):
            normal = self.templates._export_locations(main)
            self.assertEqual(len(normal.snapshot['rows']), 3)
            main_sheet = self.templates._export_locations(main, all_products=True)
            self.assertEqual(len(main_sheet.snapshot['rows']), 10)
            self.assertEqual(sum(bool(row['identity']['quant_id']) for row in main_sheet.snapshot['rows'].values()), 3)
            both = self.templates._export_locations(main | sub, all_products=True)
            self.assertEqual(len(both.snapshot['rows']), 20)
            batch = self._preview(main_sheet, {0: {5: 2}, **{q.id: {5: 2} for q in existing if q.location_id == main}})
            self.assertEqual(len(batch.line_ids.filtered('is_new')), 7)
            batch.action_confirm()
            self.assertEqual(len(batch.line_ids.quant_id), 10)
            self.assertEqual(set(batch.line_ids.quant_id.mapped('location_id').ids), {main.id})
        wizard = self.env['tha.inventory.count.download'].create({'location_ids': [Command.set(main.ids)]})
        self.assertFalse(wizard.all_products)
        with patch.object(type(self.templates), '_export_locations', autospec=True) as mocked:
            mocked.return_value = main_sheet
            wizard.all_products = True
            wizard.action_download()
            self.assertTrue(mocked.call_args.kwargs['all_products'])
