import base64
import csv
import hashlib
import io
import json
import logging
import math
from collections import defaultdict
from datetime import timedelta
import pytz

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.tools import date_utils

from .common import internal, require_manager

_logger = logging.getLogger(__name__)


class InventoryCountValuation(models.Model):
    _inherit = 'tha.inventory.count.import'

    def action_review_valuation(self):
        require_manager(self.env)
        return self._review_historical_valuation()

    def _review_historical_valuation(self):
        self.ensure_one()
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset(['state', 'valuation_signature'])
        if self.state != 'preview' or self.count_mode != 'historical' or self.company_id != self.env.company:
            raise UserError(_('Open a historical preview in the active company to review valuation.'))

        rows = self.template_id.snapshot['rows']
        updates, invalid = [], {}
        for line in self.line_ids:
            row = rows[line.snapshot_row_id or str(line.stock_line_id)]
            product = self.env['product.product'].browse(row['identity']['product_id'])
            if product.uom_id.is_zero(line.historical_adjustment):
                continue
            try:
                quant, count = self.template_id._check_live(row, line.counts)
                if (quant != line.quant_id or quant.inventory_quantity_set
                        or product.uom_id.compare(quant.quantity, line.on_hand)
                        or product.uom_id.compare(count, line.new_count)):
                    raise UserError(_('Stock, packaging or a pending count changed. Upload again to refresh the preview.'))
                updates.append((line, row, quant, line.projected_on_hand))
            except UserError as error:
                invalid[line.id] = self._valuation_line(product, str(error))

        effective_date = self.cutoff - timedelta(seconds=1)
        if updates:
            balances = self._historical_balances([row['identity'] for line, row, quant, target in updates], self.cutoff)
            valid = []
            for line, row, quant, target in updates:
                product = self.env['product.product'].browse(row['identity']['product_id'])
                if not math.isclose(balances[self._stock_key(row['identity'])], line.cutoff_on_hand, rel_tol=0, abs_tol=1e-9):
                    invalid[line.id] = self._valuation_line(product, _('Cutoff stock changed. Upload again to refresh the preview.'))
                elif product.uom_id.compare(target, 0) < 0 or (
                    product.tracking == 'serial' and product.uom_id.compare(target, 1) > 0
                ):
                    invalid[line.id] = self._valuation_line(product, _('Projected current stock is invalid for this inventory line.'))
                else:
                    valid.append((line, row, quant, target))
            updates = valid
        plans, results, diagnostics = self._historical_valuation_plan(updates, effective_date)
        results.update(invalid)
        for line in self.line_ids.browse(results):
            internal(line).write(results[line.id])
        internal(self).write({
            'valuation_signature': self._valuation_digest(plans, results),
            'valuation_reviewed_at': fields.Datetime.now(),
            'valuation_stability_report': self._valuation_stability_csv(diagnostics),
            'valuation_stability_rows': diagnostics,
        })
        self._sync_resolution_drafts()
        return {
            'type': 'ir.actions.act_window', 'name': _('Historical Valuation Review'),
            'res_model': 'tha.inventory.count.import.line',
            'views': [(self.env.ref('tha_stock_packaging_inventory_import.inventory_count_valuation_review_list').id, 'list')],
            'domain': [('id', 'in', list(results))],
        }

    def _valuation_line(self, product, blocker=False, **values):
        return {
            'internal_reference': product.default_code or '',
            'valuation_cutoff_qty': 0,
            'valuation_cutoff_value': 0,
            'valuation_unit_cost': 0,
            'valuation_cost_source': False,
            'valuation_projected_cutoff': 0,
            'valuation_projected_current': 0,
            'valuation_reporting_at': False,
            'valuation_projected_operational': 0,
            'valuation_blocker': blocker,
            **values,
        }

    def _valuation_digest(self, plans, reviews):
        payload = json.dumps((plans, reviews), sort_keys=True, separators=(',', ':'), allow_nan=False)
        return hashlib.sha256(payload.encode()).hexdigest()

    def _historical_valuation_plan(self, updates, effective_date):
        company = self.company_id
        global_blocker = False
        if (company.partner_id.tz or 'UTC') != self.cutoff_timezone:
            global_blocker = _('The company timezone changed. Upload again to review the cutoff.')
        elif any(company[field] and self.count_date <= company[field] for field in
                 ('fiscalyear_lock_date', 'hard_lock_date') if field in company._fields):
            global_blocker = _('The count date is in a closed accounting period.')
        if global_blocker and not updates:
            raise UserError(global_blocker)

        grouped = defaultdict(list)
        for line, row, quant, target in updates:
            grouped[row['identity']['product_id']].append((line, row, quant, target))
        plans, reviews, diagnostics = {}, {}, []
        for product_id, entries in grouped.items():
            product = self.env['product.product'].sudo().with_company(company).browse(product_id)
            plan, review = self._plan_product_valuation(product, entries, effective_date, global_blocker)
            if not global_blocker and 'valuation' in product._fields and product.cost_method == 'average':
                rows = self._valuation_stability_rows(product, plan, effective_date)
                diagnostics.extend(rows)
                if plan:
                    plan['stability'] = rows
                if any(row[-1] != 'Stable' for row in rows):
                    reason = _('Earlier stock values could change. Open Resolve Issues, review the suggested '
                               'cost and send the supporting closing report to Finance. '
                               'Technical detail: historical receipts depend on live cost.')
                    review['valuation_blocker'] = ' '.join(filter(None, [review['valuation_blocker'], reason]))
            if plan:
                plans[product_id] = plan
            for line, row, quant, target in entries:
                reviews[line.id] = dict(review)
        stable = [row for row in diagnostics if row[-1] == 'Stable' and row[-2]]
        if not self.company_id.currency_id.is_zero(self._stability_difference(stable)):
            affected = {self.env['stock.move'].browse(row[3]).product_id.id for row in stable}
            for row in stable:
                row[-1] = 'Changes'
            for product_id in affected:
                for line, row, quant, target in grouped[product_id]:
                    reviews[line.id]['valuation_blocker'] = _(
                        'Cumulative dated valuation differences in this batch exceed currency precision. '
                        'Download the valuation stability CSV from the batch.'
                    )
        return plans, reviews, diagnostics

    @staticmethod
    def _stability_difference(rows):
        by_move = defaultdict(float)
        for row in rows:
            by_move[row[3]] = max(by_move[row[3]], abs(row[-2] or 0))
        return sum(by_move.values())

    def _valuation_stability_rows(self, product, plan, cutoff):
        # A product-level cost record anchors native dated standard cost, even
        # when native Odoo falls back to its earliest record.
        if self.env['product.value'].sudo().search_count([
            ('company_id', '=', self.company_id.id), ('product_id', '=', product.id),
            ('move_id', '=', False), ('lot_id', '=', False),
        ], limit=1):
            return []

        projected_cost = None
        if plan and not product.uom_id.is_zero(plan['current_qty']):
            projected_cost = plan['expected_operational_value'] / plan['current_qty']
        elif (plan and product.standard_price == 0 and plan['cutoff_value'] == 0
              and plan['expected_operational_value'] == 0 and product._run_avco() == (0, 0)
              and not any(self._valued_moves(product).mapped('value'))):
            # Native replay can retain the last average after an issue empties
            # stock. Only project zero when both that average and value are zero.
            projected_cost = 0
        reporting_at = fields.Datetime.to_datetime(plan['reporting_at']) if plan else cutoff
        rows = []
        for move in self._valued_moves(product).filtered('is_in'):
            horizons = {move.date, reporting_at}
            if move.date <= cutoff:
                horizons.add(cutoff)
            for at_date in sorted(date for date in horizons if date >= move.date):
                # The native valuation API accepts an explicit fallback cost.
                # The difference isolates only the quantity priced by fallback,
                # including a partial bill or quotation.
                original = move._get_value_data(at_date=at_date)
                fallback_qty = (move._get_value(at_date=at_date, forced_std_price=2)
                                - move._get_value(at_date=at_date, forced_std_price=1))
                if math.isclose(fallback_qty, 0, rel_tol=0, abs_tol=1e-9):
                    continue
                if move._tha_dated_evidence(at_date):
                    continue
                projected = (None if projected_cost is None else
                             original['value'] + fallback_qty * (projected_cost - product.standard_price))
                difference = None if projected is None else projected - original['value']
                status = ('Uncertain' if difference is None else
                          'Stable' if self.company_id.currency_id.is_zero(difference) else 'Changes')
                rows.append([
                    self.company_id.display_name, product.default_code or '', product.display_name,
                    move.id, move.reference, str(move.date), str(at_date),
                    original.get('description'), product.standard_price, projected_cost,
                    original['value'], projected, difference, status,
                ])
        # Count each receipt once even if the review probed several dates.
        # Sum magnitudes so rounding deltas cannot offset each other.
        if not self.company_id.currency_id.is_zero(self._stability_difference(rows)):
            for row in rows:
                if row[-1] == 'Stable' and row[-2]:
                    row[-1] = 'Changes'
        return rows

    def _valuation_stability_csv(self, rows):
        if not rows:
            return False
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow([
            'Company', 'Product code', 'Product', 'Move ID', 'Move reference', 'Move date UTC',
            'Replay as of UTC', 'Valuation source', 'Live unit cost', 'Projected unit cost',
            'Original dated value', 'Projected dated value', 'Difference', 'Status',
        ])
        for row in rows:
            writer.writerow([
                "'" + cell if isinstance(cell, str) and cell.lstrip().startswith(('=', '+', '-', '@'))
                else cell for cell in row
            ])
        return base64.b64encode(output.getvalue().encode('utf-8-sig'))

    def _plan_product_valuation(self, product, entries, cutoff, global_blocker):
        company = self.company_id
        currency = company.currency_id
        review = self._valuation_line(product, global_blocker)
        if global_blocker:
            return None, review
        if 'valuation' not in product._fields:
            review['valuation_cost_source'] = _('Stock accounting is not installed.')
            return None, review

        locations = self.env['stock.location'].browse([row['identity']['location_id'] for line, row, quant, target in entries])
        if product.valuation == 'real_time' and (locations.valuation_account_id or product.property_stock_inventory.valuation_account_id):
            review['valuation_blocker'] = _('%s: the correction can generate accounting entries before the move is dated.', product.display_name)
            return None, review
        if product.cost_method not in ('average', 'standard') or product.lot_valuated:
            review['valuation_blocker'] = _('%s: this costing configuration is unsupported for historical apply.', product.display_name)
            return None, review

        moves = self._valued_moves(product)
        before = moves.filtered(lambda move: move.date <= cutoff)
        later = moves - before
        cutoff_qty = sum(self._valued_delta(move) for move in before)
        deltas = [line.historical_adjustment for line, row, quant, target in entries]
        corrected_qty = cutoff_qty + sum(deltas)
        uom = product.uom_id
        if product.cost_method == 'standard':
            cost = product._get_standard_price_at_date(cutoff)
            cutoff_value = cutoff_qty * cost
            source = _('Standard cost at cutoff')
        else:
            cost, cutoff_value = product._run_avco(at_date=cutoff)
            source = _('AVCO at cutoff')
        review.update(valuation_cutoff_qty=cutoff_qty, valuation_cutoff_value=cutoff_value)

        reason = False
        if uom.compare(corrected_qty, 0) < 0:
            reason = _('The corrected company-wide cutoff stock would remain negative.')
        elif (uom.is_zero(cutoff_qty) and not currency.is_zero(cutoff_value)
              or (cutoff_qty * cutoff_value < 0 and not currency.is_zero(cutoff_value))
              or (product.cost_method == 'average' and not currency.is_zero(cutoff_value)
                  and (cost <= 0 or currency.compare_amounts(cutoff_qty * cost, cutoff_value)))):
            audit_rows = self.env['stock.avco.report'].sudo().search([
                ('company_id', '=', company.id), ('product_id', '=', product.id),
                ('date', '<=', cutoff),
            ], order='date, id') if 'stock.avco.report' in self.env else []
            if audit_rows:
                audit_value = 0.0
                audit_qty = 0.0
                for record in audit_rows:
                    if record.res_model_name == 'product.value':
                        audit_value = record.value * audit_qty
                    else:
                        audit_qty += record.quantity
                        audit_value += record.value
                reason = _(
                    'Company cutoff quantity and valuation disagree. Replay: %(qty)s units, %(value)s. '
                    'AVCO Justification: %(report_qty)s units, %(report_value)s. '
                    'Recorded moves: %(audit_qty)s units, %(audit_value)s. Last reference: %(reference)s.',
                    qty=cutoff_qty, value=currency.format(cutoff_value), audit_qty=audit_qty,
                    audit_value=currency.format(audit_value), reference=audit_rows[-1].reference,
                    report_qty=audit_rows[-1].total_quantity,
                    report_value=currency.format(audit_rows[-1].total_value),
                )
            else:
                reason = _('Company cutoff quantity and valuation disagree. Reconcile the dated stock history.')
        elif product.cost_method == 'standard' and not math.isclose(cost, product.standard_price, rel_tol=1e-9, abs_tol=1e-9):
            reason = _('Standard cost changed since the cutoff.')
        elif product.cost_method == 'average' and any(delta < 0 for delta in deltas) and cutoff_qty <= 0:
            reason = _('A decrease requires positive company stock at the cutoff.')
        elif product.cost_method == 'average' and (uom.is_zero(cutoff_qty) or currency.is_zero(cutoff_value)):
            cost, source, reason = self._resolve_cutoff_cost(product, entries, before, cutoff, cutoff_qty, corrected_qty)

        review.update(valuation_unit_cost=cost, valuation_cost_source=source)
        if reason:
            review['valuation_blocker'] = _('%(product)s: %(reason)s', product=product.display_name, reason=reason)
            return None, review

        # _run_avco replays stock.move values as floats and does not round each
        # incoming/outgoing layer to the currency quantum. Keep the planned
        # corrections at that same precision; rounding each line here can make
        # the projected balance drift from Odoo's replay by half a currency unit.
        corrections = [delta * cost for delta in deltas]
        if uom.is_zero(corrected_qty):
            projected_cutoff = 0
        elif cutoff_qty < 0:
            if len(deltas) != 1 or deltas[0] <= 0:
                review['valuation_blocker'] = _('%s: the negative cutoff must be cleared by one positive correction.', product.display_name)
                return None, review
            projected_cutoff = corrected_qty * corrections[0] / deltas[0]
        else:
            projected_cutoff = cutoff_value + sum(corrections)
        review['valuation_projected_cutoff'] = projected_cutoff
        # Match the primary report's company-local end of month. Anchor the
        # date to the reviewed timeline so a retry does not depend on wall time.
        timezone = pytz.timezone(self.cutoff_timezone)
        latest = later[-1].date if later else cutoff
        local_latest = pytz.UTC.localize(latest).astimezone(timezone)
        next_month = date_utils.start_of(date_utils.add(local_latest, months=1), 'month')
        reporting_at = (timezone.localize(next_month.replace(tzinfo=None))
                        .astimezone(pytz.UTC).replace(tzinfo=None) - timedelta(seconds=1))
        review['valuation_reporting_at'] = fields.Datetime.to_string(reporting_at)

        resets = self.env['product.value'].sudo().search_count([
            ('company_id', '=', company.id), ('product_id', '=', product.id),
            ('move_id', '=', False), ('date', '>', cutoff),
        ], limit=1)
        if resets:
            reason = _('A later manual cost reset requires separate valuation review.')
        else:
            current_qty, expected_reporting_value, reason = self._replay_valued_moves(
                product, later, corrected_qty, projected_cutoff, cost,
                reporting_at=reporting_at if product.cost_method == 'average' else None,
            )
            review['valuation_projected_current'] = expected_reporting_value
        if reason:
            review['valuation_blocker'] = _('%(product)s: %(reason)s', product=product.display_name, reason=reason)
            return None, review

        # Native undated replay uses stored inbound move values, whereas the
        # dated replay above asks each receipt for its value at the cutoff.
        # With positive opening stock and only later receipts, the reviewed
        # correction at the cutoff is linear on both bases. A later issue,
        # negative opening or reset can change the weighted cost of that delta.
        stored_baseline = None
        operational_qty, expected_operational_value, operational_blocker = self._replay_valued_moves(
            product, later, corrected_qty, projected_cutoff, cost,
        )
        if (product.cost_method == 'average' and uom.compare(cutoff_qty, 0) > 0
                and (all(delta > 0 for delta in deltas) or all(delta < 0 for delta in deltas))
                and all(move.is_in and not move.is_out and not move.is_dropship
                        for move in later)):
            stored_baseline = product._run_avco()[1]
            if deltas[0] < 0:
                later_value = sum(move.value for move in later)
                stored_cutoff_cost = (stored_baseline - later_value) / cutoff_qty
                expected_operational_value = stored_baseline + sum(deltas) * stored_cutoff_cost
            else:
                expected_operational_value = stored_baseline + sum(corrections)
        if operational_blocker:
            review['valuation_blocker'] = operational_blocker
            return None, review
        if product.cost_method == 'average':
            review['valuation_projected_operational'] = expected_operational_value

        return {
            'method': product.cost_method, 'cost': cost, 'cutoff_qty': corrected_qty,
            'cutoff_value': projected_cutoff, 'current_qty': current_qty,
            'reporting_at': fields.Datetime.to_string(reporting_at),
            'expected_reporting_value': expected_reporting_value,
            'expected_operational_value': expected_operational_value,
            'stored_baseline': stored_baseline,
            'corrections': [[line.id, delta, value] for (line, row, quant, target), delta, value in zip(entries, deltas, corrections)],
            'later_moves': [[move.id, str(move.date), self._valued_delta(move), move.value] for move in later],
        }, review

    def _valued_moves(self, product):
        company = self.company_id
        return self.env['stock.move'].sudo().search([
            ('company_id', '=', company.id), ('product_id', '=', product.id), ('state', '=', 'done'),
            '|', '|', ('is_in', '=', True), ('is_out', '=', True), ('is_dropship', '=', True),
        ], order='date, id')

    def _valued_delta(self, move):
        return (int(move.is_in) - int(move.is_out)) * move._get_valued_qty()

    def _resolve_cutoff_cost(self, product, entries, before, cutoff, cutoff_qty, corrected_qty):
        if product.uom_id.is_zero(corrected_qty):
            return 0, _('No stock or value remains at the cutoff'), False
        approvals = [line for line, row, quant, target in entries if line.approved_cost_by]
        if approvals:
            approved = approvals[0]
            if any(line.approved_cutoff_cost != approved.approved_cutoff_cost for line in approvals):
                return 0, False, _('The approved unit costs for this product disagree.')
            return approved.approved_cutoff_cost, _(
                'Approved cutoff cost by %(user)s, evidence %(reference)s',
                user=approved.approved_cost_by.name, reference=approved.approved_cost_reference,
            ), False
        reset = self.env['product.value'].sudo().search([
            ('company_id', '=', self.company_id.id), ('product_id', '=', product.id),
            ('move_id', '=', False), ('lot_id', '=', False), ('date', '<=', cutoff),
        ], order='date desc, id desc', limit=1)
        receipt = before.filtered(lambda move: (
            move.is_in and not move.is_out and move.location_id.usage == 'supplier'
            and move._get_valued_qty() > 0
        ))[-1:]
        if reset and (not receipt or reset.date >= receipt.date) and reset.value > 0:
            return reset.value, _('Dated product cost record #%s', reset.id), False
        if receipt and (not reset or receipt.date > reset.date) and receipt.value > 0:
            return receipt.value / receipt._get_valued_qty(), _('Dated receipt %s', receipt.reference), False
        currency = self.company_id.currency_id
        if reset and (not receipt or reset.date >= receipt.date) and reset.value == 0 and reset.date.year > 1:
            return 0, _('Zero cost recorded on %(date)s, cost record #%(id)s', date=reset.date, id=reset.id), False
        if (receipt and (not reset or receipt.date > reset.date)
                and currency.is_zero(receipt.value) and currency.is_zero(receipt._get_value(at_date=cutoff))):
            return 0, _('Zero-valued supplier receipt %(reference)s dated %(date)s',
                        reference=receipt.reference, date=receipt.date), False
        return 0, False, _('No reliable cutoff cost was found. Enter an approved cutoff unit cost and its evidence.')

    def _replay_valued_moves(self, product, moves, quantity, value, cost, reporting_at=None):
        currency = self.company_id.currency_id
        for move in moves:
            if move.is_dropship or (move.is_in and move.is_out):
                return quantity, value, _('Later move %s has a valuation direction that requires separate review.', move.reference)
            delta = self._valued_delta(move)
            if not delta:
                continue
            if delta > 0:
                value += move._get_value(at_date=reporting_at) if reporting_at else move.value
            else:
                unit_cost = cost if product.cost_method == 'standard' else (value / quantity if quantity else 0)
                expected = -delta * unit_cost
                if product.uom_id.compare(quantity + delta, 0) < 0 or currency.compare_amounts(move.value, expected):
                    return quantity, value, _('Later outgoing move %s would require a cost or journal correction.', move.reference)
                value -= expected
            quantity += delta
            if product.uom_id.is_zero(quantity):
                value = 0
        return quantity, value, False

    def _apply_valuation_plan(self, moves, plans, cutoff):
        currency = self.company_id.currency_id
        actual_differences = defaultdict(float)
        for product_id, plan in plans.items():
            corrections = moves.sudo().filtered(lambda move: move.product_id.id == product_id)
            if corrections.account_move_id or (
                'analytic_account_line_ids' in corrections._fields and corrections.analytic_account_line_ids
            ):
                raise UserError(_('A correction generated accounting or analytic entries. The batch was rolled back.'))
            reviews = {line_id: (delta, amount) for line_id, delta, amount in plan['corrections']}
            adjusted = set()
            manual_values = []
            for move in corrections:
                move_line = move.move_line_ids
                if len(move_line) != 1 or not move.is_valued or (move.is_in == move.is_out):
                    raise UserError(_('Odoo generated an unexpected valued adjustment. The batch was rolled back.'))
                quant = self.line_ids.browse(list(reviews)).filtered(lambda line: (
                    line.quant_id.location_id == (move_line.location_dest_id if move.is_in else move_line.location_id)
                    and line.quant_id.lot_id == move_line.lot_id
                    and line.quant_id.owner_id == move_line.owner_id
                    and line.quant_id.package_id == (move_line.result_package_id if move.is_in else move_line.package_id)
                ))
                if len(quant) != 1 or quant.id in adjusted:
                    raise UserError(_('Odoo did not match the reviewed inventory line. The batch was rolled back.'))
                delta, amount = reviews[quant.id]
                if move.product_id.uom_id.compare(self._valued_delta(move), delta):
                    raise UserError(_('Odoo posted a different valued quantity. The batch was rolled back.'))
                adjusted.add(quant.id)
                if plan['method'] == 'average':
                    # The reviewed cost is already established for these new
                    # moves. A native value dated at the cutoff also anchors
                    # their valuation in later monthly replays.
                    manual_values.append({
                        'move_id': move.id, 'company_id': self.company_id.id, 'date': cutoff,
                        'value': abs(amount), 'description': _('Historical packaging count %s at cutoff cost', self.name),
                    })
                elif currency.compare_amounts(move.value, abs(amount)):
                    raise UserError(_('Odoo posted a different standard-cost value. The batch was rolled back.'))
            if adjusted != set(reviews):
                raise UserError(_('An adjustment was missing. The batch was rolled back.'))
            product = corrections.product_id.with_company(self.company_id)
            if manual_values:
                self.env['product.value'].sudo().create(manual_values)
                for values in manual_values:
                    move = corrections.browse(values['move_id'])
                    # Native move-specific values drive inbound valuation. For outbound
                    # adjustments native computes COGS from current cost, so set only
                    # this newly created move to the reviewed historical amount.
                    if move.is_out:
                        move.value = values['value']
                    if currency.compare_amounts(move.value, values['value']):
                        raise UserError(_('Odoo posted a different adjustment value. The batch was rolled back.'))
                product._update_standard_price()
                for row in plan['stability']:
                    move = corrections.browse(row[3])
                    historical_value = move._get_value(at_date=fields.Datetime.to_datetime(row[6]))
                    if not currency.is_zero(historical_value - row[10]):
                        raise UserError(_(
                            'The dated value of historical move %(move)s changed. The batch was rolled back.',
                            move=move.reference or move.id,
                        ))
                    actual_differences[move.id] = max(
                        actual_differences[move.id], abs(historical_value - row[10]),
                    )
                if not currency.is_zero(sum(actual_differences.values())):
                    raise UserError(_('Cumulative historical valuation changed. The batch was rolled back.'))
                cutoff_value = product._run_avco(at_date=cutoff)[1]
                reporting_at = fields.Datetime.to_datetime(plan['reporting_at'])
                actual_reporting_value = product._run_avco(at_date=reporting_at)[1]
                actual_operational_value = product._run_avco()[1]
                if _logger.isEnabledFor(logging.DEBUG):
                    for move in self._valued_moves(product):
                        _logger.debug(
                            "Historical valuation batch=%s company=%s product=%s move=%s "
                                "reference=%s date=%s delta=%s stored=%s dated_cutoff=%s dated_reporting=%s",
                            self.id, self.company_id.id, product_id, move.id,
                            move.reference, move.date, self._valued_delta(move), move.value,
                            move._get_value(at_date=cutoff) if move.is_in and move.date <= cutoff else None,
                                move._get_value(at_date=reporting_at) if move.is_in else None,
                        )
                # Odoo's AVCO replay uses unrounded float arithmetic for move
                # layers. Compare using a small absolute tolerance for binary
                # float noise, while retaining currency comparison as the
                # guard against a real monetary discrepancy.
                tolerance = min(currency.rounding / 2, 0.005)
                if (not math.isclose(cutoff_value, plan['cutoff_value'], rel_tol=0, abs_tol=tolerance)
                        or not math.isclose(actual_reporting_value, plan['expected_reporting_value'],
                                            rel_tol=0, abs_tol=tolerance)
                        or not math.isclose(actual_operational_value, plan['expected_operational_value'],
                                            rel_tol=0, abs_tol=tolerance)):
                    _logger.warning(
                        "Historical valuation mismatch batch=%s company=%s product=%s "
                        "stored baseline=%s dated cutoff actual=%s expected=%s "
                        "dated reporting at %s actual=%s expected=%s undated operational actual=%s expected=%s",
                        self.id, self.company_id.id, product_id, plan['stored_baseline'],
                        cutoff_value, plan['cutoff_value'], reporting_at,
                        actual_reporting_value, plan['expected_reporting_value'],
                        actual_operational_value, plan['expected_operational_value'],
                    )
                    raise UserError(_(
                        '%(product)s did not reconcile. Cutoff %(cutoff)s, expected %(expected_cutoff)s. '
                        'Dated reporting (%(reporting_at)s): %(reporting)s, expected %(expected_reporting)s. '
                        'Undated operational: %(operational)s, expected %(expected_operational)s. '
                        'The batch was rolled back.',
                        product=product.display_name, cutoff=cutoff_value, expected_cutoff=plan['cutoff_value'],
                        reporting_at=reporting_at, reporting=actual_reporting_value,
                        expected_reporting=plan['expected_reporting_value'],
                        operational=actual_operational_value,
                        expected_operational=plan['expected_operational_value'],
                    ))
            current_moves = self._valued_moves(product)
            cutoff_moves = current_moves.filtered(lambda move: move.date <= cutoff)
            if (product.uom_id.compare(sum(self._valued_delta(move) for move in cutoff_moves), plan['cutoff_qty'])
                    or product.uom_id.compare(sum(self._valued_delta(move) for move in current_moves), plan['current_qty'])):
                raise UserError(_('Company valuation quantities changed. The batch was rolled back.'))
            later_moves = current_moves - cutoff_moves
            if later_moves.ids != [move[0] for move in plan['later_moves']]:
                raise UserError(_('The later valuation timeline changed. The batch was rolled back.'))
            for move, (move_id, date, delta, value) in zip(later_moves, plan['later_moves']):
                if (str(move.date) != date or product.uom_id.compare(self._valued_delta(move), delta)
                        or currency.compare_amounts(move.value, value)):
                    raise UserError(_('A later stock move changed. The batch was rolled back.'))
