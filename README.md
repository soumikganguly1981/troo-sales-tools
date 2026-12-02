# Troo Sales Tools (HubSpot app)

Private HubSpot app for Troo's sales teams.

- **Supplier revenue calculator**: ranks every supplier product by the commission it earns on a deal. Shown as a card on Deal records (prefilled from the deal's meters and CED, with "Save to deal") and as an app page for quick checks.
- **Matrix prices**: prices every meter on a deal from the suppliers' matrix price books, adds commission (capped by the stipulations), ranks the options, lists which suppliers aren't quoting and why, and saves the chosen option to the deal. Shown as a card on Deal records.
- **Fixed price comparison**: next.

## How it fits together

| Part | Where |
|---|---|
| Supplier stipulations | HubDB tables `stip_products`, `stip_comms_bands`, `stip_rules` (portal 26661912). Source CSVs and schema in `hubdb/` |
| Calculation | App function `stip_calculate` (source `functions-src/lib/engine.js`), so there's one engine and commission logic stays server-side |
| Deal prefill | App function `stip_deal_context`: AQ and utility from associated Meters, start date from `ced_group_date`, current supplier from the Meter's current contract supplier |
| Save to deal | App function `stip_save_estimate` writes the `est_comms_*` Deal properties. Never writes `amount` |
| UI | `shared/RevenueCalculator.tsx`, copied into the card and the page by `npm run sync` |

## Matrix prices

| Part | Where |
|---|---|
| Price books | HubSpot file manager, `Price books/Live`: one private JSON file per supplier, fuel, contract type (ACQ/REN) and region |
| Index of live books | HubDB table `price_books` (Matrix price books): status `live` / `superseded`, quote-by date, source file, checks |
| Loader | GitHub Action *Load matrix price books* runs `hubdb/load_price_books.py` every 15 minutes (weekdays 06:00-20:00 UTC) and on demand. Uses the deploy personal access key (`HUBSPOT_PERSONAL_ACCESS_KEY` environment), which needs the Files and HubDB scopes. A private app token in `HUBSPOT_PRICEBOOK_TOKEN` is used instead if set |
| Engine | `functions-src/lib/matrix.js`, pure and tested against two real Utility Click quotes in `test/matrix.test.js`. Commission caps and eligibility come from the stipulation tables through `lib/engine.js` |
| Functions | `matrix_deal_context` (the deal's meters and the live books), `matrix_price` (prices the chosen meters). Save to deal reuses `stip_save_estimate` |
| Meter fields | `mp_band`, `mp_day_share_pct` (blank = 75), `mp_hh_voltage`, `mp_metering`, `mp_gas_ldz`, `mp_gas_exit_zone`, plus `kva`, `meter_type`, the MPAN lines and AQ |
| UI | `shared/MatrixPricing.tsx`, copied into the card by `npm run sync` |

### Loading a supplier's price book

1. Drop the file into `Price books/Incoming` in the file manager: the standard UD template (named like
   `UD_Soar_YU_ELE_ACQ_241126.xlsx`), or Corona's MHHS file as sent (`CE_PPB_..._Flat_File_MHHS_<date>.xlsb`, or the
   `..._Interface_MHHS_...xlsb` workbook, which also refreshes Corona's lookups).
2. Within 15 minutes it moves to `Processed` and its books show as live. A file that fails the checks moves to `Failed`; the reason is in the Action's log.
3. A new UD supplier code goes in that supplier's `pricebook_codes` in the supplier list (HubDB `supplier_code_map`).
4. Sandbox: run the *Load matrix price books* Action by hand with target `sandbox` (uses `HUBSPOT_SETUP_TOKEN`, which needs Files + HubDB).

Corona prices are base rates (Troo's uplift is added, capped by the stipulations). They are priced by connection type and network
charging band, looked up from distributor + line loss factor (MPAN top line, last 3 digits, or Meter `mp_llf`), and by rate
structure from the SSC (Meter `mp_ssc`; the meter type is used when there's no SSC). The lookups are kept in
`hubdb/corona_lookups.json` (from Corona's Interface workbook). End of Curve products are left out until their end date is known.

To check a file without HubSpot: `python hubdb/load_price_books.py --local FILE.xlsx`

## Monthly stipulation update

1. Edit the rows in HubDB (Content > HubDB) and publish. No code release needed.
2. For a full refresh, update the CSVs in `hubdb/`, run `hubdb/load_hubdb_stips.py` in Colab (dry run first), and update `test/fixtures/` so the tests track the new month.

## Developing

Edit functions in `functions-src/`, never in `src/app/functions/`: HubSpot packages each function as one file, so `npm run build` bundles each one (with its `lib/` code inlined) into `src/app/functions/`. Commit the bundles.

```sh
npm ci           # once
npm run build    # after editing functions-src/ or shared/*.tsx
npm test         # engine + function tests against the bundles (no HubSpot needed)
```

Pushing to `main` runs the tests, then validates and uploads the project to HubSpot through GitHub Actions. It needs, in the `hubspot-production` environment: secret `HUBSPOT_PERSONAL_ACCESS_KEY` and variable `HUBSPOT_ACCOUNT_ID` (26661912). The environment is named `HUBSPOT_PERSONAL_ACCESS_KEY`.

Never commit `hubspot.config.yml`: it holds a personal access key.

## Meter Capture (deal tab)

Run at LOA Signed: bills (PDF/photo) and/or the Excel meter list in; Sites, Meters and deals out. No Contract records.
Steps: Upload > Read > Look up > Review & confirm > Add to HubSpot.

- Functions: `mc_context`, `mc_read` (one file per call: Excel read directly, bills read by Haiku then re-checked by Sonnet),
  `mc_lookup` (meters already in HubSpot, Electralink/Xoserve), `mc_commit` (`preview: true` shows the split without writing).
- Rules in `functions-src/lib/meters.js`: MPAN check digit, Excel template parsing, grouping (electricity with a CED inside
  12 months stays; gas goes to a gas deal; later CEDs go to Future Opportunity deals by fuel and year; unticked meters are
  saved to the company only), Site matching by postcode and address.
- Nothing is hard-coded to one account: object types, pipelines and stages are looked up by name.

### Environments

| Branch | Deploys to | GitHub environment | Profile |
|---|---|---|---|
| `main` | Live (26661912) | `HUBSPOT_PERSONAL_ACCESS_KEY` | `src/hsprofile.prod.json` |
| `sandbox` | Sandbox (149841037) | `HUBSPOT_SANDBOX` | `src/hsprofile.sandbox.json` |

Each environment holds that account's `HUBSPOT_PERSONAL_ACCESS_KEY` secret and `HUBSPOT_ACCOUNT_ID` variable.
The sandbox deploy runs `scripts/setup-sales-tools.mjs` first (for live, run the **Sales tools setup** workflow, dry run first). It adds the supplier list, the supplier dropdowns and the Meter Capture, customer requirements and accepted option properties.

### Switching on later
- Bill reading: add the app secret `ANTHROPIC_API_KEY`, then add it to `secretKeys` in `mc-read-hsmeta.json` and `mc-context-hsmeta.json`.
- Electralink / Xoserve: built in `functions-src/lib/registry.js` (Electralink `/v1/eac` with the NHH key pair; Xoserve
  token then `/query/v1/switch`). Switched on per app by adding these app secrets, then listing them in `secretKeys` of
  `mc-lookup-hsmeta.json` and `mc-context-hsmeta.json`: `ELECTRALINK_NHH_KEY`, `ELECTRALINK_NHH_PASSWORD`,
  `XOSERVE_CLIENT_ID`, `XOSERVE_CLIENT_SECRET`, `XOSERVE_SCOPE`, `XOSERVE_TOKEN_URL`, `XOSERVE_API_KEY`.
  The registry wins for supplier, address, postcode and consumption. If the registry postcode differs from the bill's,
  the meter number may be misread: the rep must tick "I've checked the meter number" before saving
  (Meter `mcap_lookup_result` records the outcome). Lookups run 8 at a time, 25 meters per call.

## The single supplier list

`hubdb/suppliers.csv` seeds the HubDB table `supplier_code_map`, which is the master list (names as in Utility Click).
Columns: `name`, `trades_with`, `stips_group`, `pricebook_codes`, `registry_codes`, `aliases`, `tier`, `notes`.

- Meter Capture: bill wording and registry codes resolve to a name; Meter "Incumbent supplier" holds every name.
- Pricing: the price-book loader reads `pricebook_codes`; Deal "Accepted supplier" holds the suppliers Troo trades with.
- Revenue calculator: a supplier name resolves to its stipulation group (`stips_group`).
- `test/suppliers.test.js` fails if a price-book supplier, file code or stipulation supplier isn't on the list.

## Deal fields

- Customer requirements (`req_*`), from the RFQ playbook: contract lengths, start date, green, payment method, partner, credit check. Pricing prefills durations and the start date from them.
- Accepted option (`ao_*`), from the Customer accepted playbook: supplier, product, Matrix/Bespoke, length, start date, commission, sponsorship; `ao_gross_revenue` and `ao_net_revenue` are calculated. Copied to each meter's Contract record at lock-in.
- Meter data completeness: `mcap_data_complete` / `mcap_data_missing` on the deal and `mcap_missing` on each meter, set by Meter Capture; the check before RFQ uses them.
