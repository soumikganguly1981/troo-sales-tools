// Accepted terms: what the customer accepted, meter by meter, saved as one deal line item per meter.
// Pure rules shared by the at_context / at_save functions (and tested on their own):
//  - which stage the card can edit in
//  - checks on each meter's terms
//  - commission over the contract
//  - grouping meters into supplier contracts (supplier + product + length)
//  - the deal summary fields workflows use to move the deal
// Signing is manual: the Closer marks each supplier contract signed (no PandaDoc integration).

const PRODUCTS = ['Fixed', 'Fully fixed', 'Standard', 'Pass-through', 'Flexible'];
const TERMS = [12, 24, 36, 48, 60];
const ROUTES = ['In PandaDoc with the Troo pack', 'Supplier sends it directly'];
const CREDIT = ['Passed', 'Passed with deposit', 'Failed', 'Not known yet'];
const STATUS = { draft: 'Draft', approval: 'Needs approval', ready: 'Ready', blocked: 'Blocked' };
// Commission per kWh above this needs a team leader's approval before the contract goes out.
// Placeholder until the limit is agreed (Linzi / Michael).
const COMMISSION_LIMIT = 4;
const MAX_METERS = 200;

// What the card may do at a stage, from the stage's name (IDs differ between sandbox and live).
function stageMode(label) {
  const l = String(label || '').toLowerCase();
  if (/negotiat/.test(l)) return 'edit';
  if (/contract sent/.test(l)) return 'sign';
  if (/contract signed|awaiting lock|lock-?in|closed won|closed lost/.test(l)) return 'view';
  return 'early';
}

const num = (v) => (v === '' || v == null || Number.isNaN(Number(v)) ? null : Number(v));
const day = (iso) => (iso ? String(iso).slice(0, 10) : null);
const addDay = (iso) => { if (!iso) return null; const d = new Date(`${day(iso)}T00:00:00Z`); d.setUTCDate(d.getUTCDate() + 1); return d.toISOString().slice(0, 10); };
const groupKey = (t) => `${t.supplier}|${t.product}|${t.term}`;
const groupLabel = (t) => `${t.supplier} · ${t.product} · ${t.term} months`;

// One meter's terms as sent by the card, tidied. Meter facts (number, usage, end date) come from HubSpot, never the card.
function cleanTerms(t) {
  const x = t || {};
  return {
    meterId: String(x.meterId || ''), include: x.include !== false,
    supplier: String(x.supplier || '').trim(), product: String(x.product || '').trim(), term: num(x.term),
    start: day(x.start), unit: num(x.unit), day: num(x.day), night: num(x.night), ew: num(x.ew),
    sc: num(x.sc), kvaCharge: num(x.kvaCharge), uplift: num(x.uplift), scUplift: num(x.scUplift) || 0,
  };
}

// Problems that stop a save, as short sentences. meter: { rateType, ced, fuel }.
function problems(t, meter, suppliers) {
  if (!t.include) return [];
  const out = [];
  if (!t.supplier) out.push('Choose the supplier');
  else if (suppliers && suppliers.length && !suppliers.includes(t.supplier)) out.push(`${t.supplier} isn't on the supplier list`);
  if (!PRODUCTS.includes(t.product)) out.push('Choose the product');
  if (!TERMS.includes(t.term)) out.push('Choose the contract length');
  if (!t.start) out.push('Enter the start date');
  else if (meter && meter.ced && t.start <= day(meter.ced)) out.push('Start date must be after the current contract ends');
  const rt = meter ? meter.rateType : 'single';
  if (rt === 'daynight' || rt === 'ewn' || rt === 'daynightew') { if (t.day == null || t.night == null) out.push('Enter the day and night rates'); }
  else if (t.unit == null) out.push('Enter the unit rate');
  if (t.sc == null) out.push('Enter the standing charge');
  if (t.uplift == null) out.push('Enter the commission');
  else if (t.uplift < 0 || t.uplift > 10) out.push('Commission must be between 0 and 10p/kWh');
  if (t.scUplift < 0 || t.scUplift > 100) out.push('Standing charge commission must be between 0 and 100p/day');
  return out;
}

// Commission over the contract in £: usage × unit commission plus standing charge commission, for the length.
function gross(t, aq) {
  if (!t.include || !t.term) return 0;
  return ((Number(aq) || 0) * (t.uplift || 0) / 100 + (t.scUplift || 0) * 365 / 100) * t.term / 12;
}
const overLimit = (t) => t.include && t.uplift != null && t.uplift > COMMISSION_LIMIT;
// Changes whenever an over-limit commission changes, so an approval only covers what was approved.
const approvalKey = (lines) => lines.filter(overLimit).map((t) => `${t.meterId}:${t.uplift}`).sort().join(',');

// Supplier contracts: included meters grouped by supplier, product and length.
function contracts(lines, settings) {
  const map = new Map();
  for (const t of lines) {
    if (!t.include || !t.supplier || !t.product || !t.term) continue;
    const k = groupKey(t);
    if (!map.has(k)) {
      const s = (settings && settings[k]) || {};
      map.set(k, { key: k, label: groupLabel(t), supplier: t.supplier, product: t.product, term: t.term,
        credit: CREDIT.includes(s.credit) ? s.credit : 'Not known yet', route: ROUTES.includes(s.route) ? s.route : ROUTES[0],
        signedOn: day(s.signedOn), meterIds: [] });
    }
    map.get(k).meterIds.push(t.meterId);
  }
  return [...map.values()];
}

const creditOverall = (groups) => (groups.some((g) => g.credit === 'Failed') ? 'Failed'
  : groups.length && groups.every((g) => g.credit.startsWith('Passed')) ? 'Passed' : 'Not known yet');

// Terms status the workflows read.
function termsStatus(groups, lines, approved, savedKey) {
  if (groups.some((g) => g.credit === 'Failed')) return STATUS.blocked;
  const key = approvalKey(lines);
  if (key && !(approved && key === savedKey)) return STATUS.approval;
  return STATUS.ready;
}

// Deal fields written on every save. meters: id -> { aq }.
function dealSummary(lines, groups, meters, sponsorshipPct, status) {
  const inc = lines.filter((t) => t.include && t.supplier);
  const g = inc.reduce((a, t) => a + gross(t, meters[t.meterId]?.aq), 0);
  const starts = inc.map((t) => t.start).filter(Boolean).sort();
  const signed = groups.filter((x) => x.signedOn).length;
  return {
    at_terms_status: status,
    at_suppliers: [...new Set(inc.map((t) => t.supplier))].join('; '),
    at_contract_count: String(groups.length),
    at_contracts_signed: String(signed),
    at_all_signed: groups.length && signed === groups.length ? 'true' : 'false',
    at_meter_count: String(inc.length),
    at_earliest_start: starts[0] || '',
    at_longest_term_months: inc.length ? String(Math.max(...inc.map((t) => t.term || 0))) : '',
    at_gross_revenue: String(Math.round(g * 100) / 100),
    at_net_revenue: String(Math.round(g * (100 - (Number(sponsorshipPct) || 0))) / 100),
    at_credit_status: creditOverall(groups),
  };
}

// Line item fields for one meter. Price is 0 so HubSpot never changes the deal Amount from line items.
function lineItem(t, meter, group) {
  const short = String(meter.number || '').replace(/\s/g, '').slice(-6);
  const p = {
    name: `${short || meter.id} · ${group.label}`.slice(0, 250), quantity: '1', price: '0',
    at_meter_id: String(meter.id), at_mpan: String(meter.number || ''), at_site: meter.site || '', at_fuel: meter.fuel || '',
    at_supplier: t.supplier, at_product: t.product, at_term_months: String(t.term), at_start_date: t.start,
    at_unit_rate_p: t.unit, at_day_rate_p: t.day, at_night_rate_p: t.night, at_ew_rate_p: t.ew,
    at_standing_charge_p_day: t.sc, at_kva_charge_p: t.kvaCharge, at_uplift_p_kwh: t.uplift, at_sc_uplift_p_day: t.scUplift,
    at_eac_kwh: meter.aq || 0, at_gross_commission_gbp: Math.round(gross(t, meter.aq) * 100) / 100,
    at_contract_group: group.key, at_credit_check: group.credit, at_signing_route: group.route, at_signed_on: group.signedOn || '',
  };
  for (const k of Object.keys(p)) p[k] = p[k] == null ? '' : String(p[k]);
  return p;
}

// A saved line item back to the card's terms and contract settings.
function fromLineItem(p) {
  return {
    terms: cleanTerms({ meterId: p.at_meter_id, include: true, supplier: p.at_supplier, product: p.at_product, term: p.at_term_months, start: p.at_start_date,
      unit: p.at_unit_rate_p, day: p.at_day_rate_p, night: p.at_night_rate_p, ew: p.at_ew_rate_p, sc: p.at_standing_charge_p_day,
      kvaCharge: p.at_kva_charge_p, uplift: p.at_uplift_p_kwh, scUplift: p.at_sc_uplift_p_day }),
    group: p.at_contract_group, credit: p.at_credit_check, route: p.at_signing_route, signedOn: day(p.at_signed_on),
  };
}

module.exports = { PRODUCTS, TERMS, ROUTES, CREDIT, STATUS, COMMISSION_LIMIT, MAX_METERS, stageMode, cleanTerms, problems, gross, overLimit,
  approvalKey, contracts, creditOverall, termsStatus, dealSummary, lineItem, fromLineItem, groupKey, addDay };
