# THA validation

## Copy/paste-friendly count sheets: 19.0.1.1.3 (2026-11-05)

- Unlocked visible columns and cells, including unused gray slots and reference
  labels. Hidden identity columns and the hidden metadata sheet remain locked.
- Import ignores visible reference-label changes and any values in unused gray
  slots, including text/formulas. Only valid count slots contribute to totals.
- Hidden identities, headers, duplicate rows, numeric count validation and live
  product/packaging checks remain enforced. Blank valid count slots still skip rows.
- Updated workbook instructions and regression tests for unlocked gray slots,
  ignored pasted values/labels, and protected hidden identities.
- Python/XML/manifest and whitespace checks passed. THA upgrade completed with
  0 failed, 0 errors of 24 tests (10:26:34 UTC). Odoo restarted afterward.
- Existing downloaded files retain their protection; download a fresh workbook.
  Native Excel copy/paste was not directly exercised.


## Optional All Products: 19.0.1.1.2 (2026-11-05)

- Added All Products, unchecked by default, below Locations.
- Unchecked exports only existing inventory lines. Checked includes every eligible
  product at each selected location, including products without stock history.
- Selected inventory lines still take precedence; blank locations still mean all
  internal locations. Existing lot/serial requirements and import safeguards remain.
- Regression scenario covers 10 products: 3 in Main, 5 in Sub, 2 nowhere;
  expected exports are 3 existing-only, 10 Main/all-products, 20 Main+Sub/all-products,
  with Main import updating 3 lines and creating 7.
- Python/XML/manifest and whitespace checks passed.
- THA upgrade passed with 0 failed, 0 errors of 24 tests (09:04:35 UTC).
  The 10-product import scenario passed. Odoo restarted after the upgrade.
- Live ORM checks confirmed the wizard field, unchecked default, installed version
  19.0.1.1.2, and successful HTTP startup in the project log.


## Compact actions and location pills: 19.0.1.1.1 (2026-11-05)

- Shortened Physical Inventory buttons to Download Counts and Upload Counts.
- Replaced the single location selector with Locations (many2many_tags).
  Empty selection retains all-location behavior; selected inventory lines retain precedence.
- Python/XML/manifest and whitespace checks passed. THA upgrade passed;
  0 failed, 0 errors of 23 module tests (08:37:07 UTC). Odoo restarted afterward.
- Post-repair exports passed: 102 rows for two selected locations and 807 rows
  for all Shop Sphere internal locations. Verification templates were rolled back.
  The live wizard view includes location_ids with many2many_tags, and installed
  version is 19.0.1.1.1.
- Browser navigation timed out again; visual verification remains pending.
- Separately repaired local THA Shop Sphere packaging links through ORM:
  6 products, 12 links, 11 inventory-unit-specific packaging records, plus
  reactivation of the shared Test inventory unit. Shared Units-based packaging
  and other companies' product links were left unchanged.
- The repair asserted unchanged on-hand/count values and stock-move count.
  Audit: outputs/repair_shop_sphere_packaging_20261105.log in the project root.
  This is a local data repair, not a module migration or production deployment.


## Missing inventory lines: 19.0.1.1.0 (2026-11-05)

- Python AST, XML parsing, manifest data-file checks and Git whitespace checks passed.
- THA upgrade and full module suite passed: 0 failed, 0 errors of 22 tests
  (project server log, 2026-11-05 08:21:54 UTC; 89.96 seconds).
- Coverage includes 950 products, missing-line zero counts and repeat imports,
  a quant appearing after preview, exact/all-location scope, tracked-product exclusion,
  row limits, wizard actions, legacy version-1 workbooks, tampering, company access,
  conversions and stale counts. Fixtures are rolled back by Odoo's test framework.
- The initial run exposed existing THA products with invalid packaging conversions;
  location tests now explicitly isolate their product fixtures. Real exports still
  reject invalid conversions with product-specific errors.
- Corrected an older protection assertion: formatRows/formatColumns false in OOXML
  means formatting is allowed, matching the existing workbook behavior.
- Final THA upgrade exited 0, Odoo restarted, and server logs confirm HTTP service.
- Authenticated HTTP checks verified installed version 19.0.1.1.0, empty/selected
  download actions and the download wizard view after restart.
- Visual browser verification could not complete because browser navigation and
  focus commands repeatedly timed out. Both wizard layouts still need visual review.
- No production deployment or historical inventory adjustment was performed.


## Count sheet layout and protection: 19.0.1.0.5 (2026-10-21)

- Moved Lot / Serial, Stock Package, and Owner after the loose and packaging
  count fields. Updated upload parsing to validate the new visible layout.
- Enabled protected-sheet row and column formatting. Only yellow count cells
  remain editable; columns may be resized/hidden/unhidden, including the
  intentionally hidden technical ID columns.
- Python syntax and Git whitespace checks passed. THA module upgrade completed
  successfully, and Odoo was restarted. The test suite was not run.

Date: 2026-10-13. Version: 19.0.1.0.2.

## Installation and runtime

- Installed separately in Docker Odoo 19 database `THA`.
- Upgraded with:

  ```text
  docker exec odoo_19 odoo -d THA -u tha_stock_packaging_inventory_import --test-enable --test-tags /tha_stock_packaging_inventory_import --stop-after-init --http-port=8079 --max-cron-threads=0
  ```

- Command exited successfully. Odoo restarted afterward.
- Project `logs/server.log` reports `0 failed, 0 error(s) of 17 tests` at
  2026-10-13 06:29:31 UTC. The suite took 50.39 seconds, including fixture setup
  for 950 products.
- Verified installed module state and version through read-only database query.
- Authenticated HTTP verification confirmed both buttons in the combined
  Physical Inventory view. The download action returned HTTP 200 and a readable
  workbook for existing THA quant 330 (Coke, YGN/Stock/Ahlone).
- Workbook shows inventory unit ml, Bot (250 ml), Box (1250 ml), unlocked yellow
  count cells, locked labels, hidden identifiers and very-hidden template token.
  No conversion formulas or macros. Count and instruction sheets rendered and
  visually inspected. Download left this quant's counts and on-hand quantity
  unchanged.

## Coverage

- Mixed counts: Coke 100 + 3 x 250 + 2 x 1250 = 3350 ml;
  Sprite 0 + 1 x 250 + 2 x 1000 = 2250 ml.
- Preview does not update counts. Confirmation replaces exact existing counts.
- No extra quants, stock moves, accounting moves or changes to on-hand quantity.
- Zero counts, all-blank rows, invalid numbers, negative numbers, formulas,
  booleans, overflow and counts in disabled packaging slots.
- Altered labels, hidden IDs, headers and repeated stock-line IDs.
- Deleted quant IDs, changed locations, inventory precision and company scope.
- Removed packaging and changed conversion factors, including ancestor units,
  validated at upload and immediately before confirmation.
- Fresh export reflects changed packaging and newly added inventory lines.
- Separate lots, locations, stock packages and owners; lot/serial restrictions.
- Sum before rounding, fractional counts and packaging label rename.
- Concurrent count changes after preview block every update in the batch.
- Audit immutability, administrator permission checks, repeat-confirm protection,
  upload wizard and download actions.
- 950 products with different packaging sets exported, parsed, previewed and
  confirmed in rollback-managed test transactions. Existing quant count and
  on-hand quantities stayed unchanged.

## Remaining verification

- Native Microsoft Excel 2016 open/edit/save interaction was not performed.
  Standard XLSX protection and numeric validation were inspected programmatically;
  there are no modern Excel function dependencies.
- Browser rendering of the Odoo screens was not exercised. View installation,
  combined view buttons, HTTP download and wizard/model actions were verified.
- Production installation has not been performed. THA test records roll back;
  this validation did not submit physical counts on ordinary existing stock lines.
- Existing unrelated addon manifest warnings remain in the project log. Expected
  rejection tests also emit translation-source warnings from common helper
  functions; these are not test errors.

## Upload button RPC correction: 19.0.1.0.3

- Removed `@api.model` from the upload list-button method. Odoo's button RPC
  passes selected record IDs, which must be consumed as the method's recordset.
  The decorator previously made those IDs an unexpected positional argument.
- Added regression checks using Odoo `call_kw` with both an empty selection and
  selected inventory lines, beyond the original direct method test.
- Python/XML syntax and manifest data paths checked successfully.
- Upgraded THA and reran all 17 tests: zero failures/errors, 51.80 seconds.
  Project log confirmation: 2026-10-13 06:47:46 UTC.
- Restarted Odoo and verified authenticated HTTP calls to the actual
  `/web/dataset/call_button` endpoint with `args=[[]]` and `args=[[330]]`.
  Both returned the upload wizard action successfully. Its form view loaded
  with Preview Counts. No inventory values were written during HTTP verification.
- The first HTTP attempt arrived during restart and returned
  `RemoteDisconnected`; retry after startup succeeded.

## Product details in packaging errors: 19.0.1.0.4 (2026-10-15)

- Reference-unit validation now includes product display name/internal reference,
  packaging and inventory unit during download, upload and confirmation.
- Download collects every invalid product/packaging pair, deduplicating products
  repeated across inventory lines, and rejects before creating a template.
- Python/XML syntax, manifest data paths and Git whitespace checks passed.
- THA upgrade and all 19 module tests passed: zero failures/errors in 26.24s
  (project log: 2026-10-15 04:20:19 UTC). New tests cover multiple affected
  products, duplicate inventory lines, upload/confirmation details and no count
  writes on rejection.
- The first run had one test failure because archived packaging is filtered out
  by the existing membership check. The corrected regression uses mismatched
  reference units to exercise the requested conversion error.
- Restarted Odoo. Browser dialog rendering was not visually verified.
