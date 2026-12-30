# Physical Inventory Counts by Packaging

Odoo 19 addon for importing packaging counts into existing or missing Physical Inventory lines.
It creates missing quants only on confirmation, without applying inventory adjustments,
changing on-hand quantity, or posting valuation entries.

## Workflow

1. Select the correct company. Open Inventory → Operations → Physical Inventory.
2. Click **Download Counts**. Selected saved lines export only those lines.
   With no selection, choose one or more Locations using the pills, or leave them blank for all active
   internal locations in the current company. By default, only existing inventory lines are exported. Enable **All Products**
   to include every active stock-managed product available to the company at each selected
   location, including products with no stock history.
   Products requiring lot/serial tracking need an existing inventory line with that identity.
3. Enter numbers in the yellow count cells. Product, location, inventory unit,
   and count fields come first; lot/serial, stock package, and owner details
   follow the count fields. Active product packagings are ordered by conversion
   size. Gray slots are unused. Visible cells, including gray unused cells, allow copy/paste. Hidden metadata
   stays locked. Visible labels are ignored on import; identities and conversions
   come from the saved template. Keep column headers unchanged. Row heights and column widths can be adjusted, and
   columns can be hidden or unhidden. This includes the intentionally hidden
   technical ID columns. No formulas, dropdowns or macros are required. The standard `.xlsx`
   format is designed for Excel 2016; native Excel 2016 interaction has not been
   verified in this run.
4. Leave every count blank to skip a line. On a counted line, blank count cells
   mean zero. Enter an explicit zero to record zero stock.
5. Click **Upload Counts**, choose the file, and **Preview Counts**.
6. Review old/new counts and conversions. Click **Update Counted Quantities**.
7. Click **View Inventory Lines**. Apply using Odoo's normal **Apply** workflow.

Example: 100 ml + 3 bottles containing 250 ml + 2 boxes containing 1250 ml
replaces the existing counted quantity with 3350 ml. Re-uploading replaces the
absolute count; it never adds another 3350 ml.

## Refresh and validation

Download fresh templates when products or packagings change. Snapshots are saved
on the server and scoped to the current company/database. Hidden workbook IDs
are validated against that snapshot. Counted packaging membership and conversion
factors are rechecked on upload and confirmation. Unit precision changes, stale
stock identities and counts/stock changed after preview block confirmation.
Missing untracked products receive template rows without creating inventory lines.
Preview shows which lines will be created. A line appearing after preview requires
a fresh preview. Existing version-1 workbooks remain supported.
Packaging reference-unit errors identify the product (including its internal
reference), packaging and inventory unit. Downloads list all affected products
and packagings once, even when a product has multiple inventory lines.
Different lots, serials, locations, stock packages and owners retain separate rows.
Serial-number totals must be zero or one; tracked counts require an existing lot.

Counts must be finite nonnegative numbers. Text, formulas, duplicate template-row
IDs, modified hidden identities and unexpected columns are rejected. Visible label edits
and values pasted into gray unused slots are ignored. Blank rows/products are never reset to zero. Omitted rows remain untouched.

Inventory administrators can use these actions. Multi-company rules and normal
stock quant access rights apply. All rows validate before any write, and ORM row
locks protect confirmation. Template and import audit records are immutable to
ordinary RPC writes; successful batches cannot be confirmed twice.

Audit history: Inventory → Operations → Packaging Count Imports. Each batch keeps
the source file, entered packaging counts, conversion factors, previous count,
new count, responsible user and confirmation time.

## Dependencies and checks

- `stock`; Python `openpyxl` and `xlsxwriter`.
- Maximum 20,000 exported rows and 10 MB uploaded `.xlsx` files.
- Run Odoo tests with `--test-tags /tha_stock_packaging_inventory_import`.
- Tests run inside rollback-managed Odoo transactions; test records are not
  intended for normal inventory use.

See [VALIDATION.md](VALIDATION.md) for the THA installation and validation results.

## Historical counts

Select **Historical Count** in **Upload Counts** and enter a past count date.
Preview shows the converted quantity, on-hand stock at the end of that date
in the company contact timezone (UTC when unset), the historical adjustment,
current on-hand, and projected current on-hand. Preview does not stage quantities
in Physical Inventory. Blank counts are skipped and explicit zero counts are included.

**Adjustment Reference** defaults to the count month followed by **Closing**,
for example **Nov Closing**. Inventory administrators can edit it before
applying or on an already applied historical batch. Saving an applied batch
renames only its linked adjustments, without reposting the count. The batch
retains the previous references and who changed them.

An inventory manager opens **Review Valuation** before applying a historical
batch. Every changed row shows the internal reference, cutoff quantity and
value, proposed unit cost and evidence, projected cutoff and current values,
and any blocker. A manager can record an approved October unit cost and its
supporting reference when dated evidence is missing. Explicitly select
**Approve Documented Zero Cost** when the supporting evidence confirms zero.
After approving a cost, return to the batch and run **Review Valuation** again.

The review shows the dated count cutoff and the dated reporting value through
the end of the month containing the last subsequent valued move, or the count
month when there are no later valued moves. These dates use the company
timezone. Compare the primary Stock Valuation Report with the same end date
and timezone. The separately labeled undated operational value is checked
against Odoo's live AVCO and can differ because live replay uses stored
incoming move values.

When a receipt depends on live product cost, the batch provides a **Valuation
Stability CSV**. It lists the receipt, dated valuation source and horizon,
original value, projected value, and difference. Review all flagged receipts
before applying. The batch blocks when an existing dated value is projected
to change or the projected value cannot be established. Apply recomputes the
checks before posting. Export again after refreshing the valuation review.

**Review Valuation** creates draft resolutions for receipts whose dated values
could change. Open **Resolve Valuation Blockers** to preview them together.
Suggestions preserve the receipt's existing dated cost and remain proposals
until confirmed. The preview replays the proposals together, including the
change per product and in total at the previous closings and reporting cutoff.
The financial preview separates closing totals from product details. Use
**Show Differences Only** to focus on changes while keeping the closing totals
visible. Editing a proposed cost clears the preview and any authorization
based on it. Run **Preview All** again before confirming.
Existing batches from earlier versions pick up their active drafts when you
review the batch or open **Resolve Valuation Blockers**. Costs and evidence
already entered on a draft are retained.

Inventory administrators can **Confirm All** when replay verifies that dated
values stay the same. If the preview cannot verify stability, an Accounting
administrator opens the batch from **Packaging Count Imports** and selects
**Resolve Valuation Blockers**. Accounting administrators without Inventory
menu access can open a direct link to the batch from an Inventory administrator.
Use **Valuation Evidence** on the batch to review draft and approved evidence.
A change to a previous closing requires authorization by a second Accounting
administrator. The importer records the reason automatically. A closing report
can be attached once under **Advanced Details** and retained with the
resolutions, but it is optional.

Approved evidence is immutable and supplies only the otherwise unresolved
cost for that receipt during dated replay, effective from the receipt date.
The confirmation changes neither the stored receipt value nor accounting
entries. It refreshes **Review Valuation** automatically. Apply when the review
has cleared. Future batches reuse confirmed evidence. A new historical AVCO
receipt posted by this addon also receives a native move-specific valuation
record at the reviewed cost and movement date, so it does not need a separate
resolution in a later batch.

Apply rechecks the review against live stock and valuation. Eligible AVCO
corrections use the reviewed cutoff cost, including exact-zero deficit
corrections and decreases from positive stock. Subsequent receipts keep their
original values. Inconsistent history, unsupported costing and later moves
that would require separately correcting recorded costs or journal entries
remain blocked. A failed reconciliation rolls back the entire batch.
