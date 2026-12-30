import hashlib
import math
from datetime import timedelta

import pytz

from odoo import _, api, Command, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import date_utils, format_date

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
    resolution_id = fields.Many2one('tha.inventory.count.resolution', readonly=True, ondelete='restrict')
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
    suggested_cost = fields.Float(string='Suggested Unit Cost', readonly=True)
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
        editing = not (set(vals) - _INPUTS)
        if not editing:
            require_internal(self.env)
        else:
            resolutions = self.resolution_id
            for resolution in resolutions.sorted(lambda record: record.batch_id.id):
                resolution._lock_scope()
            self.sorted('id').lock_for_update()
            self.invalidate_recordset(['state'])
            if any(r.state != 'draft' or r.company_id != self.env.company for r in self):
                raise AccessError(_('Only drafts in the active company can be edited.'))
            if vals.get('document') and len(vals['document']) > 4 * ((MAX_FILE_BYTES + 2) // 3):
                raise UserError(_('Attach Finance evidence of 10 MB or less.'))
            vals = dict(vals, impact=False, impact_data=False, authorized_by=False, authorized_at=False)
        result = super().write(vals)
        if editing and resolutions:
            internal(resolutions).write(resolutions._preview_reset_values())
        return result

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
        if not math.isfinite(self.unit_cost) or self.unit_cost < 0:
            raise UserError(_('Enter a nonnegative unit cost.'))

    def _impact_snapshot(self, proposals=None):
        product = self.product_id.sudo().with_company(self.company_id)
        move = self.move_id.sudo().with_company(self.company_id)
        batch = self.batch_id
        tz = pytz.timezone(batch.cutoff_timezone)
        cutoff = batch.cutoff - timedelta(seconds=1)
        last_closed = date_utils.start_of(batch.count_date, 'month')
        # Always compare the two months preceding the count, and every
        # intervening month if the evidence reaches back further.
        proposals = self if proposals is None else proposals
        earliest = min(proposals.mapped('effective_at'))
        move_month = date_utils.start_of(pytz.UTC.localize(earliest).astimezone(tz).date(), 'month')
        month = min(move_month, date_utils.add(last_closed, months=-2))
        horizons = []
        while month < last_closed:
            month = date_utils.add(month, months=1)
            boundary = fields.Datetime.to_datetime(month)
            horizon = tz.localize(boundary).astimezone(pytz.UTC).replace(tzinfo=None) - timedelta(seconds=1)
            horizons.append((str(month - timedelta(days=1)), horizon, True))
        horizons.append((str(batch.count_date), cutoff, False))
        candidate = product.with_context(_tha_evidence_preview=(_PREVIEW, tuple(proposals.ids)))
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
            candidate = Evidence.browse(preview[1]).filtered(
                lambda record: record.move_id == self and record.effective_at <= at_date
            )
            if candidate:
                return candidate[:1]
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
        existing = self._sync_resolution_drafts()
        return {'type': 'ir.actions.act_window', 'name': _('Resolve Valuation Blockers'),
                'res_model': existing._name, 'view_mode': 'list,form',
                'domain': [('id', 'in', existing.ids)]}

    def _sync_resolution_drafts(self):
        Evidence = self.env['tha.inventory.count.evidence']
        existing = Evidence.search([('batch_id', '=', self.id)])
        resolution = self.env['tha.inventory.count.resolution'].search([('batch_id', '=', self.id)], limit=1)
        values = []
        legacy = Evidence.browse()
        default_reason = _('Preserve the existing dated stock value and verify it against the closing valuations.')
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
                'suggested_cost': row[8],
            }
            draft = drafts.get(move.id)
            if draft:
                if not draft.resolution_id:
                    legacy |= draft
                    # Older drafts may already contain a cost entered by staff.
                    # Only seed a proposal when the previous draft is blank.
                    if not draft.unit_cost and not draft.document and not draft.reason:
                        snapshot['unit_cost'] = snapshot['suggested_cost']
                    if not draft.reason:
                        snapshot['reason'] = default_reason
                    internal(draft).write(dict(snapshot, impact=False, impact_data=False,
                                               authorized_by=False, authorized_at=False))
                elif (draft.source_at != at_date or draft.effective_at != move.date
                        or draft.evidence_qty != qty or draft.stored_value != move.value
                        or draft.suggested_cost != snapshot['suggested_cost']
                        or not draft.currency_id.is_zero(draft.original_value - row[10])
                        or not draft.currency_id.is_zero(draft.projected_value - snapshot['projected_value'])):
                    if draft.unit_cost == draft.suggested_cost:
                        snapshot['unit_cost'] = snapshot['suggested_cost']
                    internal(draft).write(dict(snapshot, impact=False, impact_data=False,
                                               authorized_by=False, authorized_at=False))
            else:
                values.append(dict(snapshot, unit_cost=row[8], reason=default_reason))
        if (values or legacy) and not resolution:
            resolution = internal(self.env['tha.inventory.count.resolution']).create({'batch_id': self.id})
        if resolution:
            for vals in values:
                vals['resolution_id'] = resolution.id
            if legacy:
                internal(legacy).write({'resolution_id': resolution.id})
        existing |= internal(Evidence).create(values)
        return existing

    def action_open_resolution(self):
        self.ensure_one()
        self.check_access('read')
        if self.env.user.has_group('stock.group_stock_manager'):
            self.action_resolve_valuation_blockers()
        elif not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_('Only Inventory or Accounting administrators can open valuation resolutions.'))
        resolution = self.env['tha.inventory.count.resolution'].search([('batch_id', '=', self.id)], limit=1)
        if not resolution:
            raise UserError(_('There are no resolution drafts yet. Ask an Inventory administrator to run Review Valuation.'))
        return resolution.action_preview_all() if resolution.pending_count else resolution._open()

    def action_view_valuation_evidence(self):
        self.ensure_one()
        self.check_access('read')
        if not (self.env.user.has_group('stock.group_stock_manager')
                or self.env.user.has_group('account.group_account_manager')):
            raise AccessError(_('Only Inventory or Accounting administrators can review valuation evidence.'))
        return {
            'type': 'ir.actions.act_window', 'name': _('Historical Valuation Evidence'),
            'res_model': 'tha.inventory.count.evidence', 'view_mode': 'list,form',
            'domain': [('batch_id', '=', self.id)], 'target': 'current',
        }


class HistoricalValuationResolution(models.Model):
    _name = 'tha.inventory.count.resolution'
    _description = 'Resolve Historical Inventory Valuation Issues'
    _rec_name = 'batch_id'
    _batch_unique = models.Constraint('UNIQUE(batch_id)', 'A batch can only have one resolution workspace.')

    batch_id = fields.Many2one('tha.inventory.count.import', required=True, ondelete='restrict')
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    evidence_ids = fields.One2many('tha.inventory.count.evidence', 'resolution_id')
    document = fields.Binary(string='Optional Closing Report', attachment=False)
    document_name = fields.Char()
    preview_data = fields.Json(readonly=True)
    preview_summary = fields.Text(readonly=True)
    preview_failure = fields.Text(readonly=True)
    preview_status = fields.Selection([
        ('ready', 'Ready to Confirm'),
        ('review', 'Accounting Review Required'),
        ('blocked', 'Cannot Confirm'),
    ], compute='_compute_preview_status')
    preview_message = fields.Char(compute='_compute_preview_status')
    can_confirm = fields.Boolean(compute='_compute_preview_status')
    differences_only = fields.Boolean(readonly=True)
    preview_tables = fields.Html(compute='_compute_preview_tables', sanitize=False)
    requires_finance = fields.Boolean(readonly=True)
    changes_closed = fields.Boolean(readonly=True)
    pending_count = fields.Integer(compute='_compute_pending_count')
    authorized_by = fields.Many2one('res.users', readonly=True)
    authorized_at = fields.Datetime(readonly=True)
    archive_locked = fields.Boolean(compute='_compute_pending_count')

    @api.depends('evidence_ids.state', 'batch_id.valuation_stability_rows')
    def _compute_pending_count(self):
        for wizard in self:
            active_ids = {row[3] for row in wizard.batch_id.valuation_stability_rows or [] if row[-1] != 'Stable'}
            wizard.pending_count = len(wizard.evidence_ids.filtered(
                lambda row: row.state == 'draft' and row.move_id.id in active_ids
            ))
            wizard.archive_locked = any(row.state == 'approved' for row in wizard.evidence_ids)

    @api.depends_context('uid', 'company')
    @api.depends('preview_data', 'preview_failure', 'pending_count', 'authorized_by', 'batch_id.state')
    def _compute_preview_status(self):
        for wizard in self:
            data = wizard.preview_data
            wizard.can_confirm = False
            if wizard.preview_failure:
                wizard.preview_status = 'blocked'
                wizard.preview_message = wizard.preview_failure
            elif not wizard.pending_count or wizard.batch_id.state != 'preview':
                wizard.preview_status = False
                wizard.preview_message = False
            elif wizard.company_id != self.env.company:
                wizard.preview_status = 'blocked'
                wizard.preview_message = _('Switch to the company that owns this batch.')
            elif not data:
                wizard.preview_status = 'blocked'
                wizard.preview_message = _('Run Preview All to verify the current costs.')
            else:
                issue = wizard._confirmation_issue(data)
                wizard.can_confirm = not issue
                wizard.preview_status = 'review' if issue else 'ready'
                wizard.preview_message = (issue[1] if issue else
                                          _('The current preview is verified. You can confirm these costs.'))

    @api.depends('preview_data', 'differences_only')
    def _compute_preview_tables(self):
        for wizard in self:
            data = wizard.preview_data
            if not data:
                wizard.preview_tables = False
                continue
            currency = wizard.currency_id
            products = self.env['product.product'].browse([
                row[0] for row in data['products']
            ]).exists()
            by_id = {product.id: product for product in products}
            details, changed_days = [], set()
            for product_id, label, rows in data['products']:
                product = by_id.get(product_id)
                for day, prior, qty, native_before, native_after, before, after, cost_before, cost_after in rows:
                    changed = bool(currency.compare_amounts(before, after)
                                   or not math.isclose(native_before, native_after, rel_tol=0, abs_tol=1e-9)
                                   or (prior and not math.isclose(cost_before, cost_after, rel_tol=0, abs_tol=1e-9)))
                    if changed:
                        changed_days.add(day)
                    if changed or not wizard.differences_only:
                        details.append({
                            'code': product.default_code if product else '',
                            'name': product.name if product else label,
                            'date': format_date(self.env, day), 'before': currency.format(before),
                            'after': currency.format(after), 'difference': currency.format(after - before),
                            'changed': changed,
                        })
            totals = [{
                'date': format_date(self.env, day), 'difference': currency.format(report),
                'changed': day in changed_days or not currency.is_zero(report),
            } for day, native, report in data['totals']]
            wizard.preview_tables = self.env['ir.qweb']._render(
                'tha_stock_packaging_inventory_import.financial_preview_tables',
                {'totals': totals, 'details': details},
            )

    @api.model
    def _preview_reset_values(self):
        return {'preview_data': False, 'preview_summary': False, 'preview_failure': False,
                'requires_finance': False, 'changes_closed': False,
                'authorized_by': False, 'authorized_at': False}

    @api.model_create_multi
    def create(self, vals_list):
        require_internal(self.env)
        clean = self.with_context({
            key: value for key, value in self.env.context.items() if not key.startswith('default_')
        })
        return super(HistoricalValuationResolution, clean).create(vals_list)

    def write(self, vals):
        if set(vals) - {'document', 'document_name', 'evidence_ids'}:
            require_internal(self.env)
        else:
            self.ensure_one()
            self._lock_scope()
            commands = vals.get('evidence_ids', [])
            for operation, record_id, data in commands:
                if (operation != Command.UPDATE or record_id not in self.evidence_ids.ids
                        or set(data) - {'unit_cost'}):
                    raise AccessError(_('Only proposed costs on this resolution can be edited here.'))
            if {'document', 'document_name'} & vals.keys():
                if self.archive_locked:
                    raise UserError(_('The shared report is retained with the confirmed resolutions.'))
            if vals.get('document') and len(vals['document']) > 4 * ((MAX_FILE_BYTES + 2) // 3):
                raise UserError(_('Attach a report of 10 MB or less.'))
            vals = dict(vals, **self._preview_reset_values())
        return super().write(vals)

    def _open(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'name': _('Resolve Issues'),
                'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'current'}

    def _lock_scope(self):
        self.ensure_one()
        self.check_access('write')
        if not (self.env.user.has_group('stock.group_stock_manager')
                or self.env.user.has_group('account.group_account_manager')):
            raise AccessError(_('Only Inventory or Accounting administrators can resolve issues.'))
        self.batch_id.lock_for_update()
        self.lock_for_update()
        self.invalidate_recordset()
        self.batch_id.invalidate_recordset(['state', 'valuation_stability_rows'])
        if self.company_id != self.env.company or self.batch_id.state != 'preview':
            raise UserError(_('Open an inventory preview in the active company.'))

    def _proposals(self):
        self._lock_scope()
        active_ids = {row[3] for row in self.batch_id.valuation_stability_rows or [] if row[-1] != 'Stable'}
        proposals = self.evidence_ids.filtered(lambda row: row.state == 'draft' and row.move_id.id in active_ids)
        if not proposals:
            raise UserError(_('There are no pending costs to confirm. Review Valuation to refresh the batch.'))
        proposals.product_id.sorted('id').lock_for_update(allow_referencing=True)
        for record in proposals.sorted('id'):
            record._check_draft()
        return proposals

    def _bulk_snapshot(self, proposals):
        products, totals = [], {}
        closed = False
        for product, records in proposals.grouped('product_id').items():
            rows = records[0]._impact_snapshot(records)
            closed |= records[0]._closed_impact(rows)
            products.append([product.id, product.with_context(lang=None, display_default_code=True).display_name, rows])
            for day, prior, qty, before, after, report_before, report_after, old_cost, new_cost in rows:
                entry = totals.setdefault(day, [0.0, 0.0])
                entry[0] += after - before
                entry[1] += report_after - report_before

        # Prove the proposal preserves the native dated value of each affected
        # receipt at the reviewed horizons, in addition to replaying together.
        prior_rows = self.batch_id.valuation_stability_rows or []
        unchanged = True
        for record in proposals:
            move = record.move_id.sudo().with_company(self.company_id)
            candidate = move.with_context(_tha_evidence_preview=(_PREVIEW, tuple(proposals.ids)))
            for diagnostic in prior_rows:
                if diagnostic[3] == move.id:
                    at_date = fields.Datetime.to_datetime(diagnostic[6])
                    unchanged &= math.isclose(
                        move._get_value(at_date=at_date), candidate._get_value(at_date=at_date),
                        rel_tol=0, abs_tol=1e-9,
                    )
        finance = _PRIMARY_REPORT not in self.env or closed or not unchanged or any(
            not math.isclose(after, before, rel_tol=0, abs_tol=1e-9)
            or self.currency_id.compare_amounts(report_after, report_before)
            for _, _, rows in products
            for _, _, _, before, after, report_before, report_after, _, _ in rows
        )
        inputs = [
            [r.id, r.unit_cost, r.reason or '', self._document_digest(r.document)] for r in proposals.sorted('id')
        ]
        return {
            'products': products, 'totals': [[day, *totals[day]] for day in sorted(totals)],
            'finance': bool(finance), 'closed': bool(closed), 'inputs': inputs,
            'shared_document': self._document_digest(self.document),
        }

    currency_id = fields.Many2one(related='company_id.currency_id')

    @staticmethod
    def _document_digest(document):
        if not document:
            return False
        return hashlib.sha256(document.encode() if isinstance(document, str) else document).hexdigest()

    def action_preview_all(self):
        self._lock_scope()
        try:
            with self.env.cr.savepoint():
                result = self._bulk_snapshot(self._proposals())
        except AccessError:
            raise
        except UserError as error:
            internal(self).write(dict(self._preview_reset_values(), preview_failure=str(error)))
            return self._open()
        if result['closed']:
            summary = _('A previous closing valuation would change. Two Accounting administrators must review it.')
        elif result['finance']:
            summary = _('Some values could change. An Accounting administrator must review these costs.')
        else:
            summary = _('The replay verified that these costs preserve the existing dated values. You can confirm them together.')
        lines = [summary, '', _('Closing date | Combined change in Stock Valuation Report')]
        lines.extend(f'{day} | {self.currency_id.format(report_delta)}' for day, _, report_delta in result['totals'])
        lines.append('')
        for product_id, product, rows in result['products']:
            lines.append(product)
            lines.extend(f'{day}: {self.currency_id.format(before)} → {self.currency_id.format(after)}'
                         for day, _, _, _, _, before, after, _, _ in rows)
        values = {'preview_data': result, 'preview_summary': '\n'.join(lines),
                  'preview_failure': False, 'requires_finance': result['finance'], 'changes_closed': result['closed']}
        if result != self.preview_data:
            values.update(authorized_by=False, authorized_at=False)
        internal(self).write(values)
        return self._open()

    def action_show_differences(self):
        self._lock_scope()
        internal(self).write({'differences_only': True})
        return self._open()

    def action_show_all_products(self):
        self._lock_scope()
        internal(self).write({'differences_only': False})
        return self._open()

    def _verified(self, proposals):
        if self.preview_failure or not self.preview_data:
            raise UserError(_('Use Preview All again before confirming.'))
        result = self._bulk_snapshot(proposals)
        if result != self.preview_data:
            raise UserError(_('The costs or inventory changed. Use Preview All again before confirming.'))
        return result

    def _confirmation_issue(self, result):
        if result['finance'] and not self.env.user.has_group('account.group_account_manager'):
            return AccessError, _('Ask an Accounting administrator to review and confirm this preview.')
        if result['closed'] and (not self.authorized_by or self.authorized_by == self.env.user):
            return UserError, _('A different Accounting administrator must first authorize the closed valuation change.')
        return None

    def action_authorize_all(self):
        if not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_('An Accounting administrator must authorize changes to closed valuations.'))
        if not self._verified(self._proposals())['closed']:
            raise UserError(_('The preview shows no changes to previous closings.'))
        internal(self).write({'authorized_by': self.env.uid, 'authorized_at': fields.Datetime.now()})
        return self._open()

    def action_confirm_all(self):
        proposals = self._proposals()
        result = self._verified(proposals)
        issue = self._confirmation_issue(result)
        if issue:
            error, message = issue
            raise error(message)
        with self.env.cr.savepoint():
            for record in proposals:
                reason = (_('Finance confirmed this dated cost after reviewing the combined valuation preview.')
                          if result['finance'] else
                          _('Confirmed by replay: this cost preserves the existing dated receipt and closing values.'))
                if record.reason:
                    reason += '\n' + record.reason
                internal(record).write({
                    'state': 'approved', 'approved_by': self.env.uid, 'approved_at': fields.Datetime.now(),
                    'authorized_by': self.authorized_by.id if result['closed'] else False,
                    'authorized_at': self.authorized_at if result['closed'] else False,
                    'reason': reason, 'impact': self.preview_summary, 'impact_data': result['products'],
                })
            self.batch_id.sudo()._review_historical_valuation()
            internal(self).write({
                'preview_data': False, 'preview_summary': _('Costs confirmed. The valuation review has been refreshed.'),
                'requires_finance': False, 'changes_closed': False,
            })
        if self.env.user.has_group('stock.group_stock_manager'):
            return self.batch_id.open_action()
        return self._open()
