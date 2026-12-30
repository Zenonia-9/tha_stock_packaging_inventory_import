import math
from datetime import timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import date_utils

from .common import MAX_FILE_BYTES, internal, require_internal, require_manager


_PREVIEW = object()
_INPUTS = {'unit_cost', 'document', 'document_name', 'reason'}
_PRIMARY_REPORT = 'report.bi_inventory_valuation_reports.sales_daybook_template'


class HistoricalValuationEvidence(models.Model):
    _name = 'tha.inventory.count.evidence'
    _description = 'Historical Inventory Valuation Evidence'
    _rec_name = 'move_id'
    _order = 'id desc'

    batch_id = fields.Many2one('tha.inventory.count.import', required=True, ondelete='restrict')
    move_id = fields.Many2one('stock.move', required=True, ondelete='restrict', check_company=True)
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    product_id = fields.Many2one(related='move_id.product_id')
    currency_id = fields.Many2one(related='company_id.currency_id')
    move_date = fields.Datetime(related='move_id.date')
    move_qty = fields.Float(related='move_id.quantity', string='Movement Quantity')
    move_uom_id = fields.Many2one(related='move_id.product_uom', string='Movement Unit')
    cost_uom_id = fields.Many2one(related='product_id.uom_id', string='Valuation Unit')
    evidence_qty = fields.Float(string='Quantity Valued by Evidence', readonly=True, digits='Product Unit')
    stored_value = fields.Monetary(string='Stored Move Value', readonly=True)
    original_value = fields.Monetary(string='Original Dated Value', readonly=True)
    projected_value = fields.Monetary(string='Projected Dated Value', readonly=True)
    difference = fields.Monetary(string='Projected Difference', readonly=True)
    source = fields.Char(string='Current Valuation Source', readonly=True)
    effective_at = fields.Datetime(required=True, readonly=True)
    source_at = fields.Datetime(required=True, readonly=True)
    unit_cost = fields.Float(string='Proposed Historical Unit Cost')
    approved_total = fields.Monetary(string='Proposed Historical Total', compute='_compute_total')
    document = fields.Binary(string='Archived Report or Finance Evidence', attachment=False)
    document_name = fields.Char()
    reason = fields.Text(string='Approval Reason and Evidence Reference')
    impact = fields.Text(readonly=True, string='Company Closing Valuation Comparison')
    impact_data = fields.Json(readonly=True)
    authorized_by = fields.Many2one('res.users', readonly=True, string='Closed Period Authorization By')
    authorized_at = fields.Datetime(readonly=True)
    approved_by = fields.Many2one('res.users', readonly=True)
    approved_at = fields.Datetime(readonly=True)
    state = fields.Selection([('draft', 'Draft'), ('approved', 'Approved')], default='draft', required=True)

    @api.depends('unit_cost', 'evidence_qty')
    def _compute_total(self):
        for record in self:
            record.approved_total = record.unit_cost * record.evidence_qty

    @api.model_create_multi
    def create(self, vals_list):
        require_internal(self.env)
        records = self.with_context({
            key: value for key, value in self.env.context.items() if not key.startswith('default_')
        })
        return super(HistoricalValuationEvidence, records).create(vals_list)

    def write(self, vals):
        if set(vals) - _INPUTS:
            require_internal(self.env)
        else:
            self.sorted('id').lock_for_update()
            self.invalidate_recordset(['state'])
            if any(r.state != 'draft' or r.company_id != self.env.company for r in self):
                raise AccessError(_('Only drafts in the active company can be edited.'))
            if vals.get('document') and len(vals['document']) > 4 * ((MAX_FILE_BYTES + 2) // 3):
                raise UserError(_('Attach Finance evidence of 10 MB or less.'))
            vals = dict(vals, impact=False, impact_data=False, authorized_by=False, authorized_at=False)
        return super().write(vals)

    def action_open_move(self):
        self.ensure_one()
        self.check_access('read')
        self.move_id.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'stock.move',
                'res_id': self.move_id.id, 'view_mode': 'form', 'target': 'current'}

    def _check_draft(self, finance=False):
        self.ensure_one()
        self.check_access('write')
        if finance and not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_('Only Accounting administrators can authorize or approve valuation evidence.'))
        batch = self.batch_id
        batch.lock_for_update()
        self.product_id.lock_for_update(allow_referencing=True)
        self.lock_for_update()
        self.invalidate_recordset()
        batch.invalidate_recordset(['state'])
        move = self.move_id
        if (self.state != 'draft' or batch.state != 'preview'
                or self.company_id != self.env.company or move.company_id != self.company_id
                or self.effective_at != move.date
                or move.state != 'done' or not move.is_in or move.is_out or move.is_dropship
                or self.product_id.cost_method != 'average'):
            raise UserError(_('Open a draft for a completed AVCO receipt in the active company.'))
        if self.sudo().search_count([('move_id', '=', move.id), ('state', '=', 'approved')], limit=1):
            raise UserError(_('This move already has approved dated evidence. Refresh the valuation review.'))
        move = move.sudo().with_company(self.company_id)
        qty = (move._get_value(at_date=self.source_at, forced_std_price=2)
               - move._get_value(at_date=self.source_at, forced_std_price=1))
        if (self.product_id.uom_id.is_zero(qty)
                or self.product_id.uom_id.compare(qty, self.evidence_qty)
                or not self.currency_id.is_zero(move._get_value(at_date=self.source_at) - self.original_value)):
            raise UserError(_('The receipt valuation changed since the diagnostic. Refresh the valuation review.'))
        if not math.isfinite(self.unit_cost) or self.unit_cost < 0 or not self.document or not (self.reason or '').strip():
            raise UserError(_('Enter a nonnegative unit cost, attach Finance evidence, and document the reason.'))

    def _impact_snapshot(self):
        product = self.product_id.sudo().with_company(self.company_id)
        move = self.move_id.sudo().with_company(self.company_id)
        batch = self.batch_id
        tz = pytz.timezone(batch.cutoff_timezone)
        cutoff = batch.cutoff - timedelta(seconds=1)
        last_closed = date_utils.start_of(batch.count_date, 'month')
        # Always compare the two months preceding the count, and every
        # intervening month if the evidence reaches back further.
        move_month = date_utils.start_of(pytz.UTC.localize(move.date).astimezone(tz).date(), 'month')
        month = min(move_month, date_utils.add(last_closed, months=-2))
        horizons = []
        while month < last_closed:
            month = date_utils.add(month, months=1)
            boundary = fields.Datetime.to_datetime(month)
            horizon = tz.localize(boundary).astimezone(pytz.UTC).replace(tzinfo=None) - timedelta(seconds=1)
            horizons.append((str(month - timedelta(days=1)), horizon, True))
        horizons.append((str(batch.count_date), cutoff, False))
        candidate = product.with_context(_tha_evidence_preview=(_PREVIEW, self.id))
        timeline = batch._valued_moves(product)
        if timeline and timeline[-1].date > cutoff:
            date = pytz.UTC.localize(timeline[-1].date).astimezone(tz).date()
            end = date_utils.add(date_utils.start_of(date, 'month'), months=1)
            reporting_at = (tz.localize(fields.Datetime.to_datetime(end))
                            .astimezone(pytz.UTC).replace(tzinfo=None) - timedelta(seconds=1))
            horizons.append((str(end - timedelta(days=1)), reporting_at, False))
        rows = []
        for day, at_date, prior in horizons:
            quantity = sum(batch._valued_delta(m) for m in timeline if m.date <= at_date)
            before_cost, before = product._run_avco(at_date=at_date)
            after_cost, after = candidate._run_avco(at_date=at_date)
            report_before = self.currency_id.round(quantity * before_cost)
            report_after = self.currency_id.round(quantity * after_cost)
            if _PRIMARY_REPORT in self.env:
                end_date = fields.Date.to_date(day)
                scope = {'company_id': self.company_id.id, 'filter_by': 'product',
                         'product_ids': product, 'start_date': date_utils.start_of(end_date, 'month'),
                         'end_date': end_date}
                before_report = product.env[_PRIMARY_REPORT].with_context(tz=batch.cutoff_timezone)._get_lines(scope)
                after_report = candidate.env[_PRIMARY_REPORT].with_context(tz=batch.cutoff_timezone)._get_lines(scope)
                if before_report and after_report:
                    report_before = before_report[0]['total_value']
                    report_after = after_report[0]['total_value']
            rows.append([day, prior, quantity, before, after, report_before, report_after,
                         before_cost, after_cost])
        return rows

    def _closed_impact(self, rows):
        return any(prior and (self.currency_id.compare_amounts(before, after)
                              or self.currency_id.compare_amounts(report_before, report_after)
                              or not math.isclose(before_cost, after_cost, rel_tol=0, abs_tol=1e-9))
                   for day, prior, qty, before, after, report_before, report_after, before_cost, after_cost in rows)

    def action_preview_impact(self):
        self._check_draft()
        rows = self._impact_snapshot()
        text = '\n'.join(
            '%s | %s units | Unit cost %.6f → %.6f | Native %.6f → %.6f | Primary %.6f → %.6f %s' %
            (day, qty, before_cost, after_cost, before, after, report_before, report_after, self.currency_id.name)
            for day, prior, qty, before, after, report_before, report_after, before_cost, after_cost in rows
        )
        if _PRIMARY_REPORT not in self.env:
            text = _('Primary report module unavailable. The reporting column uses company valued quantity × dated cost.') + '\n' + text
        values = {'impact': text, 'impact_data': rows}
        if rows != self.impact_data:
            values.update(authorized_by=False, authorized_at=False)
        internal(self).write(values)
        return True

    def _verified_preview(self):
        rows = self._impact_snapshot()
        if rows != self.impact_data:
            raise UserError(_('Preview the current financial impact before authorizing or approving.'))
        return rows

    def action_authorize_closed_impact(self):
        self._check_draft(finance=True)
        if not self._closed_impact(self._verified_preview()):
            raise UserError(_('The preview has no change to a prior closing valuation.'))
        internal(self).write({'authorized_by': self.env.uid, 'authorized_at': fields.Datetime.now()})
        return True

    def action_approve(self):
        self._check_draft(finance=True)
        rows = self._verified_preview()
        if self._closed_impact(rows) and (not self.authorized_by or self.authorized_by == self.env.user):
            raise UserError(_('A different Accounting administrator must authorize the closed period change first.'))
        internal(self).write({'state': 'approved', 'approved_by': self.env.uid,
                              'approved_at': fields.Datetime.now()})
        internal(self.batch_id.sudo()).write({
            'valuation_signature': False, 'valuation_reviewed_at': False,
            'valuation_stability_report': False, 'valuation_stability_rows': False,
        })
        return True


class StockMove(models.Model):
    _inherit = 'stock.move'

    def _tha_dated_evidence(self, at_date):
        self.ensure_one()
        Evidence = self.env['tha.inventory.count.evidence'].sudo()
        if not at_date or self.env.company != self.company_id:
            return Evidence.browse()
        at_date = fields.Datetime.to_datetime(at_date)
        preview = self.env.context.get('_tha_evidence_preview')
        if isinstance(preview, tuple) and len(preview) == 2 and preview[0] is _PREVIEW:
            candidate = Evidence.browse(preview[1])
            if candidate.move_id == self and candidate.effective_at <= at_date:
                return candidate
        return Evidence.search([
            ('move_id', '=', self.id), ('company_id', '=', self.company_id.id),
            ('state', '=', 'approved'), ('effective_at', '<=', at_date),
        ], limit=1)

    def _get_value_from_std_price(self, quantity, std_price=False, at_date=None):
        evidence = self._tha_dated_evidence(at_date) if at_date and not std_price else False
        if evidence:
            return {
                'value': evidence.unit_cost * quantity, 'quantity': quantity,
                'description': _('Approved dated valuation evidence #%s', evidence.id),
            }
        return super()._get_value_from_std_price(quantity, std_price=std_price, at_date=at_date)


class InventoryCountImport(models.Model):
    _inherit = 'tha.inventory.count.import'

    def action_resolve_valuation_blockers(self):
        self.ensure_one()
        require_manager(self.env)
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        if self.state != 'preview' or self.count_mode != 'historical' or self.company_id != self.env.company:
            raise UserError(_('Open a historical preview in the active company.'))
        Evidence = self.env['tha.inventory.count.evidence']
        existing = Evidence.search([('batch_id', '=', self.id)])
        values = []
        seen = set()
        drafts = {record.move_id.id: record for record in existing if record.state == 'draft'}
        seen.update(record.move_id.id for record in existing if record.state != 'draft')
        products = {
            row['identity']['product_id'] for row in self.template_id.snapshot['rows'].values()
        }
        for row in self.valuation_stability_rows or []:
            if row[-1] == 'Stable' or row[3] in seen:
                continue
            move = self.env['stock.move'].browse(row[3]).exists()
            if not move or move.company_id != self.company_id or move.product_id.id not in products:
                continue
            seen.add(move.id)
            move = move.sudo().with_company(self.company_id)
            at_date = fields.Datetime.to_datetime(row[6])
            qty = (move._get_value(at_date=at_date, forced_std_price=2)
                   - move._get_value(at_date=at_date, forced_std_price=1))
            if move.product_id.uom_id.is_zero(qty):
                continue
            snapshot = {
                'batch_id': self.id, 'move_id': move.id, 'effective_at': move.date,
                'source_at': at_date,
                'stored_value': move.value, 'evidence_qty': qty, 'original_value': row[10],
                'projected_value': row[11] or 0, 'difference': row[12] or 0, 'source': row[7],
            }
            draft = drafts.get(move.id)
            if draft:
                if (draft.source_at != at_date or draft.effective_at != move.date
                        or draft.evidence_qty != qty or draft.stored_value != move.value
                        or not draft.currency_id.is_zero(draft.original_value - row[10])
                        or not draft.currency_id.is_zero(draft.projected_value - snapshot['projected_value'])):
                    internal(draft).write(dict(snapshot, impact=False, impact_data=False,
                                               authorized_by=False, authorized_at=False))
            else:
                values.append(snapshot)
        existing |= internal(Evidence).create(values)
        return {'type': 'ir.actions.act_window', 'name': _('Resolve Valuation Blockers'),
                'res_model': Evidence._name, 'view_mode': 'list,form',
                'domain': [('id', 'in', existing.ids)]}
