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
    cutoff = fields.Datetime(readonly=True, help='Exclusive UTC boundary after the count date.')
    cutoff_timezone = fields.Char(string='Company Timezone', readonly=True)
    move_ids = fields.Many2many('stock.move', string='Adjustment Moves', readonly=True)
    file_data = fields.Binary(attachment=True, readonly=True)
    filename = fields.Char(readonly=True)
    line_ids = fields.One2many('tha.inventory.count.import.line', 'batch_id', readonly=True)
    imported_by = fields.Many2one('res.users', readonly=True)
    imported_at = fields.Datetime(readonly=True)
    line_count = fields.Integer(compute='_compute_line_count')

    @api.depends('line_ids')
    def _compute_line_count(self):
        for batch in self:
            batch.line_count = len(batch.line_ids)

    @api.model_create_multi
    def create(self, vals_list):
        require_internal(self.env)
        return super().create(vals_list)

    def write(self, vals):
        require_internal(self.env)
        return super().write(vals)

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
                              cutoff=cutoff, cutoff_timezone=company_tz)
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
        self.invalidate_recordset(['state'])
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

    def _check_historical_valuation(self, updates, effective_date):
        company = self.company_id
        if (company.partner_id.tz or 'UTC') != self.cutoff_timezone:
            raise UserError(_('The company timezone changed. Upload again to review the cutoff.'))
        if any(company[field] and self.count_date <= company[field] for field in
               ('fiscalyear_lock_date', 'hard_lock_date') if field in company._fields):
            raise UserError(_('The count date is in a closed accounting period.'))
        products_checked = set()
        revaluations = {}
        blocked = []
        adjustments = defaultdict(list)
        for line, row, *_rest in updates:
            adjustments[row['identity']['product_id']].append(line.historical_adjustment)
        for line, row, quant, target in updates:
            product = self.env['product.product'].browse(row['identity']['product_id']).with_company(company)
            if 'valuation' not in product._fields:
                continue
            product = product.sudo()
            location = self.env['stock.location'].browse(row['identity']['location_id'])
            adjustment_location = product.property_stock_inventory
            if product.valuation == 'real_time' and (
                location.valuation_account_id or adjustment_location.valuation_account_id
            ):
                blocked.append(_('Row %(row)s, %(product)s: the adjustment can post accounting entries before backdating.',
                                 row=line.source_row, product=product.display_name))
                continue
            if product in products_checked:
                continue
            products_checked.add(product)
            if product.cost_method == 'standard' and math.isclose(
                product.standard_price, product._get_standard_price_at_date(effective_date),
                rel_tol=1e-9, abs_tol=1e-9,
            ):
                continue
            if product.cost_method == 'average' and not product.lot_valuated:
                historical_cost, historical_value = product._run_avco(at_date=effective_date)
                if historical_value and historical_cost > 0:
                    later_moves = self.env['stock.move'].sudo().search([
                        ('company_id', '=', company.id), ('product_id', '=', product.id),
                        ('state', '=', 'done'), ('date', '>=', self.cutoff),
                        '|', '|', ('is_in', '=', True), ('is_out', '=', True), ('is_dropship', '=', True),
                    ])
                    if historical_value > 0 and math.isclose(
                        historical_cost, product.standard_price, rel_tol=1e-9, abs_tol=1e-9,
                    ) and all(
                        math.isclose(move.value, historical_cost * move._get_valued_qty(), rel_tol=1e-9, abs_tol=1e-6)
                        for move in later_moves if move.is_in or move.is_dropship
                    ):
                        continue
                    product_adjustments = adjustments[product.id]
                    positive_rows = all(quantity > 0 for quantity in product_adjustments)
                    value_reset = self.env['product.value'].sudo().search_count([
                        ('company_id', '=', company.id), ('product_id', '=', product.id),
                        ('move_id', '=', False), ('date', '>=', self.cutoff),
                    ], limit=1)
                    if positive_rows and not value_reset and all(
                        move.is_in and not move.is_out and not move.is_dropship for move in later_moves
                    ):
                        negative_quantity = 0
                        if historical_value < 0:
                            # Use the company-wide valued quantity, including locations outside this batch.
                            # A single positive move must clear the deficit before later receipts are replayed.
                            negative_quantity = self._avco_quantity_at_cutoff(product, effective_date)
                            if (len(product_adjustments) != 1
                                    or product.uom_id.compare(negative_quantity, 0) >= 0
                                    or product.uom_id.compare(negative_quantity + product_adjustments[0], 0) <= 0):
                                blocked.append(_(
                                    '%(product)s: one addition must bring the negative company balance above zero.',
                                    product=product.display_name,
                                ))
                                continue
                        revaluations[product.id] = (
                            historical_cost, historical_value, product._run_avco()[1],
                            dict(zip(later_moves.ids, later_moves.mapped('value'))), negative_quantity,
                        )
                        continue
            blocked.append(_('%s: the historical stock cost could not be safely preserved.', product.display_name))
        if blocked:
            raise UserError(_('Review these valuation blockers before applying the batch:\n%s', '\n'.join(blocked)))

        return revaluations

    def _avco_quantity_at_cutoff(self, product, cutoff):
        moves = self.env['stock.move'].sudo().search([
            ('company_id', '=', self.company_id.id), ('product_id', '=', product.id),
            ('state', '=', 'done'), ('date', '<=', cutoff),
            '|', ('is_in', '=', True), ('is_out', '=', True),
        ])
        return sum((int(move.is_in) - int(move.is_out)) * move._get_valued_qty() for move in moves)

    # Move-specific values take effect at the same date as the stock correction.
    def _value_historical_additions(self, moves, revaluations, effective_date):
        currency = self.company_id.currency_id
        for product_id, (cost, old_value, old_current_value, later_values, negative_quantity) in revaluations.items():
            additions = moves.sudo().filtered(lambda move: move.product_id.id == product_id)
            if not additions or any(not move.is_in or not move.is_valued for move in additions):
                raise UserError(_('Odoo could not value the historical addition. The batch was rolled back.'))
            if additions.account_move_id or ('analytic_account_line_ids' in additions._fields and additions.analytic_account_line_ids):
                raise UserError(_('The historical addition generated accounting or analytic entries. The batch was rolled back.'))
            values = [{
                'move_id': move.id, 'company_id': self.company_id.id,
                'date': effective_date, 'value': currency.round(cost * move._get_valued_qty()),
                'description': _('Historical packaging count %s at cutoff average cost', self.display_name),
            } for move in additions]
            self.env['product.value'].sudo().create(values)
            product = additions.product_id.with_company(self.company_id)
            added_value = sum(value['value'] for value in values)
            expected = old_value + added_value
            later = moves.sudo().browse(later_values)
            if any(currency.compare_amounts(move.value, later_values[move.id]) for move in later):
                raise UserError(_('A later receipt value changed. The batch was rolled back.'))
            cutoff_value = product._run_avco(at_date=effective_date)[1]
            current_value = product._run_avco()[1]
            expected_current = old_current_value + added_value
            if negative_quantity:
                added_qty = additions.ensure_one()._get_valued_qty()
                corrected_qty = negative_quantity + added_qty
                if product.uom_id.compare(corrected_qty, 0) <= 0:
                    raise UserError(_('The valued adjustment did not clear the historical deficit. The batch was rolled back.'))
                # When a receipt clears negative stock, Odoo values only the positive
                # remainder at the receipt cost. Later receipts add their original values.
                expected = corrected_qty * added_value / added_qty
                expected_current = expected + sum(later_values.values())
            if (currency.compare_amounts(cutoff_value, expected)
                    or currency.compare_amounts(current_value, expected_current)):
                raise UserError(_(
                    'Historical valuation did not reconcile for %(product)s. '
                    'Cutoff value %(cutoff)s, expected %(expected)s. '
                    'Current value %(current)s, expected %(expected_current)s. The batch was rolled back.',
                    product=product.display_name, cutoff=cutoff_value, expected=expected,
                    current=current_value, expected_current=expected_current,
                ))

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
        revaluations = self._check_historical_valuation(staged, effective_date)
        moves = self.env['stock.move']
        if staged:
            # Staging and native apply run in the same transaction, with the reviewed delta
            # encoded as a current target. No pending count is exposed to other sessions.
            self._stage_counts(staged)
            quants = self.env['stock.quant'].concat(*(line.quant_id for line, _, _, _ in staged))
            reference = _('Historical count %(batch)s (%(token)s)', batch=self.id, token=uuid.uuid4().hex)
            result = quants.with_context(inventory_name=reference).action_apply_inventory(effective_date)
            if result:
                raise UserError(_('The stock adjustment has a conflict. Upload again to review current quantities.'))
            moves = moves.search([
                ('inventory_name', '=', reference), ('company_id', '=', self.company_id.id),
                ('state', '=', 'done'), ('is_inventory', '=', True),
            ])
            if (len(moves) != len(staged) or any(move.date != effective_date or not move.move_line_ids
                    or any(line.date != effective_date for line in move.move_line_ids) for move in moves)):
                raise UserError(_('Odoo did not post every adjustment at the reviewed date. The batch was rolled back.'))
            self._value_historical_additions(moves, revaluations, effective_date)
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
        require_internal(self.env)
        return super().write(vals)

    def unlink(self):
        require_internal(self.env)
        return super().unlink()
