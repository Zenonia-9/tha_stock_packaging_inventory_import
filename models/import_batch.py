import base64
import math
import uuid
from collections import defaultdict
from datetime import datetime, time, timedelta

import pytz

from odoo import _, api, fields, models, Command
from odoo.exceptions import UserError

from .common import check_quant, internal, require_internal, require_manager


class InventoryCountImport(models.Model):
    _name = 'tha.inventory.count.import'
    _description = 'Packaging inventory count import batch'
    _order = 'id desc'

    name = fields.Char(required=True, readonly=True)
    company_id = fields.Many2one('res.company', required=True, readonly=True)
    template_id = fields.Many2one('tha.inventory.count.template', required=True, readonly=True, ondelete='restrict')
    state = fields.Selection(
        [('preview', 'Preview'), ('done', 'Counts Updated'), ('applied', 'Historical Count Applied')],
        default='preview', required=True, readonly=True,
    )
    count_mode = fields.Selection(
        [('current', 'Current Count'), ('historical', 'Historical Count')],
        default='current', required=True, readonly=True,
    )
    count_date = fields.Date(readonly=True)
    adjustment_reference = fields.Char(copy=False)
    adjustment_reference_history = fields.Json(readonly=True, copy=False)
    cutoff = fields.Datetime(readonly=True, help='Exclusive UTC boundary after the count date.')
    cutoff_timezone = fields.Char(string='Company Timezone', readonly=True)
    move_ids = fields.Many2many('stock.move', string='Adjustment Moves', readonly=True)
    file_data = fields.Binary(attachment=True, readonly=True)
    filename = fields.Char(readonly=True)
    line_ids = fields.One2many('tha.inventory.count.import.line', 'batch_id', readonly=True)
    imported_by = fields.Many2one('res.users', readonly=True)
    imported_at = fields.Datetime(readonly=True)
    line_count = fields.Integer(compute='_compute_line_count')
    valuation_signature = fields.Char(readonly=True, copy=False)
    valuation_reviewed_at = fields.Datetime(readonly=True, copy=False)
    valuation_stability_report = fields.Binary(string='Valuation Stability CSV', readonly=True, copy=False)
    valuation_stability_rows = fields.Json(readonly=True, copy=False)
    valuation_issue_count = fields.Integer(compute='_compute_valuation_issue_count')

    @api.depends('valuation_stability_rows')
    def _compute_valuation_issue_count(self):
        for batch in self:
            batch.valuation_issue_count = len({
                row[3] for row in batch.valuation_stability_rows or [] if row[-1] != 'Stable'
            })
    valuation_stability_filename = fields.Char(default='valuation-stability.csv', readonly=True)

    @api.depends('line_ids')
    def _compute_line_count(self):
        for batch in self:
            batch.line_count = len(batch.line_ids)

    @api.model_create_multi
    def create(self, vals_list):
        require_internal(self.env)
        return super().create(vals_list)

    def write(self, vals):
        if set(vals) == {'adjustment_reference'}:
            return self._change_adjustment_reference(vals['adjustment_reference'])
        require_internal(self.env)
        return super().write(vals)

    @api.model
    def _default_adjustment_reference(self, count_date):
        return _('%s Closing', count_date.strftime('%b'))

    def _change_adjustment_reference(self, value):
        require_manager(self.env)
        self.check_access('write')
        reference = (value or '').strip()
        if not reference:
            raise UserError(_('Enter an adjustment reference.'))
        self.sorted('id').lock_for_update()
        self.invalidate_recordset(['state', 'move_ids', 'adjustment_reference', 'adjustment_reference_history'])
        if any(batch.count_mode != 'historical' or batch.state not in ('preview', 'applied')
               or batch.company_id != self.env.company for batch in self):
            raise UserError(_('Edit the reference on a historical count in the active company.'))

        with self.env.cr.savepoint():
            for batch in self:
                moves = batch.move_ids if batch.state == 'applied' else self.env['stock.move']
                if moves:
                    moves.check_access('write')
                    moves.sorted('id').lock_for_update(allow_referencing=True)
                    moves.invalidate_recordset(['inventory_name', 'state', 'is_inventory', 'company_id'])
                    if any(move.state != 'done' or not move.is_inventory or move.company_id != batch.company_id
                           for move in moves):
                        raise UserError(_('This batch contains a move that cannot be renamed.'))
                affected = moves.filtered(lambda move: move.inventory_name != reference)
                if batch.adjustment_reference == reference and not affected:
                    continue
                history = list(batch.adjustment_reference_history or [])
                history.append({
                    'at': fields.Datetime.to_string(fields.Datetime.now()),
                    'user_id': self.env.uid,
                    'previous_batch_reference': batch.adjustment_reference or '',
                    'previous_move_references': sorted({move.inventory_name or '' for move in affected}),
                    'reference': reference,
                })
                if affected:
                    # Native Odoo recomputes the displayed reference from this
                    # label. No stock or valuation methods are called here.
                    affected.write({'inventory_name': reference})
                super(InventoryCountImport, batch).write({
                    'adjustment_reference': reference, 'adjustment_reference_history': history,
                })
        return True

    def unlink(self):
        require_internal(self.env)
        return super().unlink()

    @api.model
    def _preview_upload(self, data, filename, count_mode="current", count_date=None):
        require_manager(self.env)
        if count_mode not in ("current", "historical"):
            raise UserError(_("Choose a valid count mode."))
        template, lines = self.env['tha.inventory.count.template']._read_upload(data)
        historical = {}
        if count_mode == 'historical':
            company_tz = self.env.company.partner_id.tz or 'UTC'
            timezone = pytz.timezone(company_tz)
            count_date = fields.Date.to_date(count_date)
            if not count_date or count_date >= datetime.now(timezone).date():
                raise UserError(_('Choose a count date before today in the company timezone.'))
            try:
                midnight = timezone.localize(
                    datetime.combine(count_date + timedelta(days=1), time.min), is_dst=None,
                )
            except (pytz.InvalidTimeError, OverflowError) as error:
                raise UserError(_('The end of this count date is ambiguous in the company timezone.')) from error
            cutoff = midnight.astimezone(pytz.UTC).replace(tzinfo=None)
            identities = [template.snapshot['rows'][line['snapshot_row_id']]['identity'] for line in lines]
            balances = self._historical_balances(identities, cutoff)
            for line, identity in zip(lines, identities):
                line['cutoff_on_hand'] = balances[self._stock_key(identity)]
            historical.update(count_mode=count_mode, count_date=count_date,
                              cutoff=cutoff, cutoff_timezone=company_tz,
                              adjustment_reference=self._default_adjustment_reference(count_date))
        return internal(self).create({
            **historical,
            'name': _('Packaging count import — %s', fields.Datetime.now()),
            'company_id': self.env.company.id, 'template_id': template.id,
            'filename': filename or 'Packaging Counts.xlsx', 'file_data': base64.b64encode(data),
            'line_ids': [Command.create(line) for line in lines],
        })

    def action_confirm(self):
        self.ensure_one()
        if self.count_mode == 'historical':
            raise UserError(_('Apply historical counts from their batch.'))
        return self._apply_reviewed_counts(historical=False)

    def action_apply_historical(self):
        self.ensure_one()
        if self.count_mode != 'historical':
            raise UserError(_('This batch is a current count.'))
        # A failure during native stock processing must roll back the entire batch.
        with self.env.cr.savepoint():
            return self._apply_reviewed_counts(historical=True)

    def _apply_reviewed_counts(self, historical):
        require_manager(self.env)
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset(['state', 'valuation_signature', 'adjustment_reference'])
        if self.state != 'preview':
            raise UserError(_('This batch has already been confirmed or applied.'))
        if self.company_id != self.env.company:
            raise UserError(_('Switch to the company used by this batch before confirming.'))
        snapshot_rows = self.template_id.snapshot['rows']
        products = self.env['product.product'].browse(sorted({
            snapshot_rows[line.snapshot_row_id or str(line.stock_line_id)]['identity']['product_id']
            for line in self.line_ids}))
        products.check_access('read')
        products.lock_for_update(allow_referencing=True)
        products.invalidate_recordset()
        quants = self.line_ids.mapped('quant_id').exists()
        if len(quants) != len(self.line_ids.filtered(lambda line: not line.is_new)):
            raise UserError(_('An inventory line was deleted or is duplicated. Upload a fresh template.'))
        quants.check_access('write')
        # ORM locks prevent two imports or an ordinary count edit from racing.
        quants.lock_for_update(allow_referencing=True)
        templates = products.product_tmpl_id
        templates.lock_for_update(allow_referencing=True)
        quants.product_id.invalidate_recordset()
        templates.invalidate_recordset()
        units = products.uom_id | products.uom_ids
        ancestors = units
        while units.relative_uom_id - ancestors:
            units = units.relative_uom_id - ancestors
            ancestors |= units
        ancestors.lock_for_update(allow_referencing=True)
        quants.invalidate_recordset()
        templates.invalidate_recordset()
        ancestors.invalidate_recordset()
        updates = []
        snapshot_rows = self.template_id.snapshot['rows']
        for line in self.line_ids:
            row = snapshot_rows.get(line.snapshot_row_id or str(line.stock_line_id))
            if not row:
                raise UserError(_('The template no longer contains this inventory line.'))
            quant, total = self.template_id._check_live(row, line.counts)
            if line.is_new and quant:
                raise UserError(_('An inventory line appeared after preview. Upload again to review it.'))
            if not line.is_new and quant != line.quant_id:
                raise UserError(_('The inventory line changed after preview. Upload again.'))
            if quant and (quant.inventory_quantity_set != line.old_count_set
                    or not math.isclose(quant.inventory_quantity, line.old_count, rel_tol=0, abs_tol=1e-12)
                    or not math.isclose(quant.quantity, line.on_hand, rel_tol=0, abs_tol=1e-12)):
                raise UserError(_('An inventory count or on-hand quantity changed after the preview. Upload again to review the current values.'))
            if not math.isclose(total, line.new_count, rel_tol=0, abs_tol=1e-12):
                raise UserError(_('The converted total changed after preview. Download a fresh template.'))
            updates.append((line, row, quant, total))
        if historical:
            return self._apply_historical_updates(updates)
        self._stage_counts(updates)
        internal(self).write({'state': 'done', 'imported_by': self.env.user.id, 'imported_at': fields.Datetime.now()})
        return self.open_action()

    def _stage_counts(self, updates):
        # Validate every row before any write. The request is one database transaction.
        for line, row, quant, total in updates:
            if not quant:
                ident = row['identity']
                quant = self.env['stock.quant'].with_context(inventory_mode=True, import_file=True).create({
                    'product_id': ident['product_id'], 'location_id': ident['location_id'],
                    'inventory_quantity': total,
                })
                expected = dict(ident, quant_id=quant.id)
                check_quant(quant, expected)
                resolved, _product = self.template_id._resolve_row(row)
                if resolved != quant:
                    raise UserError(_('The inventory line changed during confirmation. Upload again.'))
                if quant.quantity or quant.inventory_quantity != total:
                    raise UserError(_('The new inventory line changed during confirmation. Upload again.'))
                internal(line).write({'quant_id': quant.id, 'stock_line_id': quant.id})
            quant.with_context(inventory_mode=True).write({
                'inventory_quantity': total, 'inventory_quantity_set': True,
            })

    @api.model
    def _stock_key(self, identity):
        return tuple(identity[key] for key in ('product_id', 'location_id', 'lot_id', 'package_id', 'owner_id'))

    @api.model
    def _historical_balances(self, identities, cutoff):
        balances = defaultdict(float)
        keys = {self._stock_key(identity) for identity in identities}
        products, locations = map(set, zip(*(key[:2] for key in keys)))
        domain = [
            ('state', '=', 'done'), ('company_id', '=', self.env.company.id),
            ('product_id', 'in', sorted(products)), ('move_id.date', '<', cutoff),
        ]
        # A repack can change the quant key even if the physical location stays the same.
        for location, package, sign in (
            ('location_id', 'package_id', -1), ('location_dest_id', 'result_package_id', 1),
        ):
            rows = self.env['stock.move.line']._read_group(
                domain + [(location, 'in', sorted(locations))],
                ['product_id', location, 'lot_id', package, 'owner_id'], ['quantity_product_uom:sum'],
            )
            for product, place, lot, pack, owner, quantity in rows:
                key = (product.id, place.id, lot.id or 0, pack.id or 0, owner.id or 0)
                if key in keys:
                    balances[key] += sign * quantity
        return balances

    def _apply_historical_updates(self, updates):
        effective_date = self.cutoff - timedelta(seconds=1)
        balances = self._historical_balances([row['identity'] for _, row, _, _ in updates], self.cutoff)
        staged = []
        for line, row, quant, count in updates:
            if quant.inventory_quantity_set:
                raise UserError(_('Row %s already has a pending physical count.', line.source_row))
            balance = balances[self._stock_key(row['identity'])]
            product = self.env['product.product'].browse(row['identity']['product_id'])
            uom = product.uom_id
            if not math.isclose(balance, line.cutoff_on_hand, rel_tol=0, abs_tol=1e-9):
                raise UserError(_('The historical on-hand changed for row %s. Upload again to refresh the preview.', line.source_row))
            if uom.compare(count, balance):
                projected = line.on_hand + count - balance
                if uom.compare(projected, 0) < 0 or (product.tracking == 'serial' and uom.compare(projected, 1) > 0):
                    raise UserError(_('Row %s would produce an invalid current on-hand quantity.', line.source_row))
                staged.append((line, row, quant, projected))
        plans, reviews, diagnostics = self._historical_valuation_plan(staged, effective_date)
        errors = [review['valuation_blocker'] for review in reviews.values() if review['valuation_blocker']]
        if errors:
            raise UserError(_('Review these valuation blockers before applying the batch:\n%s', '\n'.join(dict.fromkeys(errors))))
        if self.valuation_signature != self._valuation_digest(plans, reviews):
            raise UserError(_('Valuation has not been reviewed or has changed. Run Review Valuation before applying.'))
        moves = self.env['stock.move']
        reference = self.adjustment_reference or self._default_adjustment_reference(self.count_date)
        if staged:
            # Staging and native apply run in the same transaction, with the reviewed delta
            # encoded as a current target. No pending count is exposed to other sessions.
            self._stage_counts(staged)
            quants = self.env['stock.quant'].concat(*(line.quant_id for line, _, _, _ in staged))
            token = uuid.uuid4().hex
            result = internal(quants).with_context(
                inventory_name=reference, _tha_packaging_adjustment_token=token,
            ).action_apply_inventory(effective_date)
            if result:
                raise UserError(_('The stock adjustment has a conflict. Upload again to review current quantities.'))
            moves = moves.search([
                ('tha_packaging_adjustment_token', '=', token), ('company_id', '=', self.company_id.id),
                ('state', '=', 'done'), ('is_inventory', '=', True),
            ])
            if (len(moves) != len(staged) or any(move.date != effective_date or not move.move_line_ids
                    or any(line.date != effective_date for line in move.move_line_ids) for move in moves)):
                raise UserError(_('Odoo did not post every adjustment at the reviewed date. The batch was rolled back.'))
            self._apply_valuation_plan(moves, plans, effective_date)
            for move in moves.sudo():
                if 'is_valued' in move._fields and move.is_valued and move.is_in:
                    historical_value = move._get_value(at_date=effective_date)
                    if self.company_id.currency_id.compare_amounts(move.value, historical_value):
                        raise UserError(_('Odoo valued an incoming adjustment differently at the cutoff. The batch was rolled back.'))
            if any(line.quant_id.product_uom_id.compare(line.quant_id.quantity, target)
                   for line, _, _, target in staged):
                raise UserError(_('Odoo did not reach the projected on-hand for every row. The batch was rolled back.'))
        internal(self).write({
            'state': 'applied', 'imported_by': self.env.user.id,
            'imported_at': fields.Datetime.now(), 'move_ids': [Command.set(moves.ids)],
            'adjustment_reference': reference,
        })
        return self.open_action()

    def action_view_adjustments(self):
        self.ensure_one()
        require_manager(self.env)
        self.check_access('read')
        return {
            'name': _('Historical Adjustment Moves'), 'type': 'ir.actions.act_window',
            'res_model': 'stock.move.line', 'view_mode': 'list,form',
            'domain': [('move_id', 'in', self.move_ids.ids)],
        }

    def open_action(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': _('Packaging Count Import'),
                'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'current'}

    def action_view_inventory(self):
        self.ensure_one()
        require_manager(self.env)
        self.check_access('read')
        action = self.env['stock.quant'].action_view_inventory()
        action['domain'] = [('id', 'in', self.line_ids.mapped('stock_line_id'))]
        return action


class InventoryCountImportLine(models.Model):
    _name = 'tha.inventory.count.import.line'
    _description = 'Packaging count conversion and previous inventory count'
    _order = 'source_row, id'

    batch_id = fields.Many2one('tha.inventory.count.import', required=True, ondelete='cascade', readonly=True)
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    quant_id = fields.Many2one('stock.quant', ondelete='set null', readonly=True)
    stock_line_id = fields.Integer(readonly=True)
    snapshot_row_id = fields.Char(readonly=True)
    is_new = fields.Boolean(string='New Inventory Line', readonly=True)
    source_row = fields.Integer(readonly=True)
    product_name = fields.Char(readonly=True)
    location_name = fields.Char(readonly=True)
    lot_name = fields.Char(readonly=True)
    package_name = fields.Char(readonly=True)
    owner_name = fields.Char(readonly=True)
    unit_name = fields.Char(readonly=True)
    counts = fields.Json(readonly=True)
    count_details = fields.Text(string='Entered Counts and Conversions', readonly=True)
    old_count = fields.Float(string='Previous Count', digits='Product Unit', readonly=True)
    old_count_set = fields.Boolean(string='Previously Counted', readonly=True)
    on_hand = fields.Float(digits='Product Unit', readonly=True)
    cutoff_on_hand = fields.Float(string='On Hand at Cutoff', digits='Product Unit', readonly=True)
    historical_adjustment = fields.Float(digits='Product Unit', compute='_compute_historical_quantities')
    projected_on_hand = fields.Float(string='Projected Current On Hand', digits='Product Unit',
                                     compute='_compute_historical_quantities')
    new_count = fields.Float(string='New Count', digits='Product Unit', readonly=True)
    internal_reference = fields.Char(readonly=True)
    valuation_currency_id = fields.Many2one(related='company_id.currency_id')
    valuation_cutoff_qty = fields.Float(string='Company Cutoff Quantity', digits='Product Unit', readonly=True)
    valuation_cutoff_value = fields.Monetary(string='Company Cutoff Value', currency_field='valuation_currency_id', readonly=True)
    valuation_unit_cost = fields.Float(string='Proposed Unit Cost', digits='Product Price', readonly=True)
    valuation_cost_source = fields.Char(string='Cutoff Cost Source', readonly=True)
    valuation_projected_cutoff = fields.Monetary(string='Projected Cutoff Value', currency_field='valuation_currency_id', readonly=True)
    valuation_reporting_at = fields.Datetime(string='Dated Reporting Cutoff', readonly=True)
    valuation_projected_current = fields.Monetary(string='Projected Dated Reporting Value', currency_field='valuation_currency_id', readonly=True)
    valuation_projected_operational = fields.Monetary(string='Projected Undated Operational Value', currency_field='valuation_currency_id', readonly=True)
    valuation_blocker = fields.Char(string='Valuation Blocker', readonly=True)
    approved_cutoff_cost = fields.Float(string='Approved Cutoff Unit Cost', digits='Product Price', copy=False)
    approved_cost_reference = fields.Char(string='Approved Cost Evidence', copy=False)
    approved_zero_cost = fields.Boolean(string='Approve Documented Zero Cost', copy=False)
    approved_cost_by = fields.Many2one('res.users', readonly=True, copy=False)
    difference = fields.Float(string='Difference from On Hand', digits='Product Unit', compute='_compute_difference')

    @api.depends('new_count', 'on_hand', 'cutoff_on_hand')
    def _compute_historical_quantities(self):
        for line in self:
            line.historical_adjustment = line.new_count - line.cutoff_on_hand
            line.projected_on_hand = line.on_hand + line.historical_adjustment

    @api.depends('new_count', 'on_hand')
    def _compute_difference(self):
        for line in self:
            line.difference = line.new_count - line.on_hand

    @api.model_create_multi
    def create(self, vals_list):
        require_internal(self.env)
        return super().create(vals_list)

    def write(self, vals):
        approval_fields = {'approved_cutoff_cost', 'approved_cost_reference', 'approved_zero_cost'}
        if not vals or set(vals) - approval_fields:
            require_internal(self.env)
            return super().write(vals)
        require_manager(self.env)
        self.check_access('write')
        batches = self.batch_id.sorted('id')
        batches.lock_for_update()
        batches.invalidate_recordset(['state', 'valuation_signature'])
        if any(batch.state != 'preview' or batch.count_mode != 'historical'
               or batch.company_id != self.env.company for batch in batches):
            raise UserError(_('Approve cutoff costs on a historical preview in the active company.'))
        for line in self:
            cost = vals.get('approved_cutoff_cost', line.approved_cutoff_cost)
            evidence = (vals.get('approved_cost_reference', line.approved_cost_reference) or '').strip()
            zero = vals.get('approved_zero_cost', line.approved_zero_cost)
            if not math.isfinite(cost) or cost < 0 or (zero and cost):
                raise UserError(_('Use a nonnegative finite cost. Select the zero-cost option only for zero.'))
            approved = bool(evidence and (cost or zero))
            super(InventoryCountImportLine, line).write({**vals, 'approved_cost_by': self.env.uid if approved else False})
        internal(batches).write({'valuation_signature': False, 'valuation_reviewed_at': False,
                                 'valuation_stability_report': False, 'valuation_stability_rows': False})
        return True

    def unlink(self):
        require_internal(self.env)
        return super().unlink()
