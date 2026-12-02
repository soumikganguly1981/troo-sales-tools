// Matrix engine tests. The two worked examples are real Utility Click Instant Quotes:
// the engine must reproduce Utility Click's annual cost and total commission exactly.
const test = require('node:test');
const assert = require('node:assert/strict');
const { priceMeter, groupOptions, splitUsage, meterFromProps } = require('../functions-src/lib/matrix');

const book = (meta, rows) => {
  const cols = Object.keys(rows[0]);
  return { meta: { contract_type: 'ACQ', ...meta }, cols, rows: rows.map((r) => cols.map((c) => r[c])) };
};

test('Economy 7: British Gas Acq DD SC, 36 months, matches Utility Click (IAD348Q)', () => {
  // UC showed 27.55p day / 20.33p night with 3p commission included, 70p/day, 41,796 kWh split 31,347 / 10,449
  const b = book({ supplier: 'British Gas' }, [{
    product: 'Acq DD SC', rate_type: 'daynight', profile: '04', band: null, aq_min: 0, aq_max: 100000, term: 36,
    start_from: '2026-11-01', start_to: '2028-12-31', day: 24.55, night: 17.33, unit: null, ew: null, sc_p_day: 70,
  }]);
  const m = { fuel: 'E', region: '12', profile: '04', rateType: 'daynight', aq: 41796, dayShare: null, start: '2028-02-12' };
  const { options } = priceMeter(m, [b], { commission: { 'British Gas': 3 } });
  assert.equal(options.length, 1);
  assert.equal(Math.round(options[0].annual), 11016);
  assert.equal(Math.round(options[0].totalComms), 3762);
  assert.equal(options[0].rates.day, 27.55);
  assert.equal(options[0].splitAssumed, true);
});

test('Economy 7: Corona standing charge in £/month is converted (loader stores p/day)', () => {
  // UC: 28.177p / 21.523p incl. 4p, £15.044 a month, 48 months -> £11,262, comms £6,687
  const scPerDay = (15.044 * 12 * 100) / 365;
  const b = book({ supplier: 'Corona Energy' }, [{
    product: 'Excl Smart Standard', rate_type: 'daynight', profile: null, band: null, aq_min: 0, aq_max: 200000, term: 48,
    start_from: null, start_to: null, day: 24.177, night: 17.523, unit: null, ew: null, sc_p_day: scPerDay,
  }]);
  const m = { fuel: 'E', region: '12', profile: '04', rateType: 'daynight', aq: 41796, start: '2028-02-12' };
  const { options } = priceMeter(m, [b], { commission: { 'Corona Energy': 4 } });
  assert.equal(Math.round(options[0].annual), 11262);
  assert.equal(Math.round(options[0].totalComms), 6687);
});

test('Half hourly: Smartest SmartFix 24 months matches Utility Click (CLU766Q)', () => {
  // UC: 31.37p / 22.97p incl. 0.4p, 169.38p/day, capacity 0, 25,715 kWh split 19,286 / 6,429 -> £8,145, comms £206
  const b = book({ supplier: 'Smartest Energy Business' }, [{
    product: 'SmartFix', rate_type: 'hh', profile: null, band: null, aq_min: 0, aq_max: 100000, term: 24,
    start_from: null, start_to: null, day: 30.97, night: 22.57, unit: null, ew: null, sc_p_day: 169.38, kva_p_kva_month: 0,
  }]);
  const m = { fuel: 'HH', region: '15', rateType: 'hh', aq: 25715, start: '2026-12-16', kva: null };
  const { options } = priceMeter(m, [b], { commission: { 'Smartest Energy Business': 0.4 } });
  assert.equal(Math.round(options[0].annual), 8145);
  assert.equal(Math.round(options[0].totalComms), 206);
});

test('commission never goes above the stipulated cap', () => {
  const b = book({ supplier: 'British Gas' }, [{ product: 'X', rate_type: 'single', term: 12, unit: 20, sc_p_day: 50, aq_min: 0, aq_max: 1e6 }]);
  const m = { fuel: 'E', rateType: 'single', aq: 10000, start: '2027-01-01' };
  const { options } = priceMeter(m, [b], { commission: { 'British Gas': 5 }, caps: { 'British Gas': { comms: 2.5, fail: [] } } });
  assert.equal(options[0].commission, 2.5);
});

test('a supplier ruled out by the stipulations is listed as missing with the reason', () => {
  const b = book({ supplier: 'British Gas' }, [{ product: 'X', rate_type: 'single', term: 12, unit: 20, sc_p_day: 50 }]);
  const m = { fuel: 'E', rateType: 'single', aq: 10000, start: '2027-01-01' };
  const { options, missing } = priceMeter(m, [b], { caps: { 'British Gas': { comms: 3, fail: ['Start date must be on or before 01/05/2028'] } } });
  assert.equal(options.length, 0);
  assert.match(missing[0].reason, /Start date/);
});

test('quotes missing explains which check ruled the supplier out', () => {
  const b = book({ supplier: 'Yu Energy' }, [
    { product: 'Fix Energy Plan', rate_type: 'single', profile: '03', band: '1', aq_min: 1, aq_max: 15000, term: 12, unit: 22, sc_p_day: 60 },
    { product: 'Fix Energy Plan', rate_type: 'single', profile: '03', band: '1', aq_min: 15001, aq_max: 25000, term: 12, unit: 21, sc_p_day: 60 },
  ]);
  const m = { fuel: 'E', rateType: 'single', profile: '03', band: '1', aq: 90000, start: '2027-01-01' };
  const { missing } = priceMeter(m, [b], {});
  assert.equal(missing[0].supplier, 'Yu Energy');
  assert.match(missing[0].reason, /consumption band/);
});

test('renewal books show only to the supplier\'s own customers', () => {
  const acq = book({ supplier: 'British Gas', contract_type: 'ACQ' }, [{ product: 'Acq', rate_type: 'single', term: 12, unit: 20, sc_p_day: 50 }]);
  const ren = book({ supplier: 'British Gas', contract_type: 'REN' }, [{ product: 'Ren', rate_type: 'single', term: 12, unit: 19, sc_p_day: 50 }]);
  const base = { fuel: 'E', rateType: 'single', aq: 10000, start: '2027-01-01' };
  assert.deepEqual(priceMeter({ ...base, current: 'Shell Energy' }, [acq, ren]).options.map((o) => o.product), ['Acq']);
  assert.deepEqual(priceMeter({ ...base, current: 'British Gas' }, [acq, ren]).options.map((o) => o.product), ['Ren']);
});

test('identical prices collapse into one option listing both products', () => {
  const b = book({ supplier: 'British Gas' }, [
    { product: 'Acq DD SC', rate_type: 'single', term: 36, unit: 20, sc_p_day: 70 },
    { product: 'Acq DD SC (Renewable)', rate_type: 'single', term: 36, unit: 20, sc_p_day: 70 },
  ]);
  const { options } = priceMeter({ fuel: 'E', rateType: 'single', aq: 10000, start: '2027-01-01' }, [b]);
  const g = groupOptions(options);
  assert.equal(g.length, 1);
  assert.deepEqual(g[0].products, ['Acq DD SC', 'Acq DD SC (Renewable)']);
});

test('usage split defaults to 75/25 and respects a meter\'s own share', () => {
  assert.deepEqual(splitUsage(1000, 'daynight', null), { day: 750, night: 250, assumed: true });
  assert.deepEqual(splitUsage(1000, 'daynight', 60), { day: 600, night: 400, assumed: false });
});

test('meter facts come from the MPAN, meter type and the new fields', () => {
  const m = meterFromProps('9', { utility: 'NHH', meter_number: '1200012345678', top_line_meter_number: '04 801 123', meter_type: 'Economy 7', aq: '41796', latest_end_date: '2028-02-11' });
  assert.equal(m.fuel, 'E');
  assert.equal(m.region, '12');
  assert.equal(m.profile, '04');
  assert.equal(m.rateType, 'daynight');
  assert.equal(m.start, '2028-02-12');
  assert.match(m.notes.join(' '), /band/);
  const g = meterFromProps('10', { utility: 'Gas', mp_gas_ldz: 'nt', aq: '50000' });
  assert.equal(g.region, 'NT');
  assert.equal(g.fuel, 'G');
  const hh = meterFromProps('11', { utility: 'Half Hourly Electric', meter_number: '1500000000000', aq: '25715' });
  assert.equal(hh.fuel, 'HH');
  assert.equal(hh.rateType, 'hh');
});

test('no-price reason names the real blocker: a start date past the book window', () => {
  const objs = [
    { product: 'Fix', rate_type: 'single', profile: '03', band: '1', aq_min: 1, aq_max: 300000, term: 12, start_from: '2026-11-24', start_to: '2027-11-30', unit: 25, sc_p_day: 60 },
    { product: 'Fix', rate_type: 'daynight', profile: '03', band: '1', aq_min: 1, aq_max: 300000, term: 12, start_from: '2026-11-24', start_to: '2027-11-30', day: 25, night: 20, sc_p_day: 60 },
    { product: 'Fix', rate_type: 'daynight', profile: '04', band: '1', aq_min: 1, aq_max: 300000, term: 12, start_from: '2026-11-24', start_to: '2027-11-30', day: 25, night: 20, sc_p_day: 60 },
  ];
  const cols = [...new Set(objs.flatMap(Object.keys))];
  const book = { meta: { supplier: 'Yu Energy', contract_type: 'ACQ' }, cols, rows: objs.map((o) => cols.map((c) => o[c] ?? null)) };
  const m = { fuel: 'E', region: '10', profile: '03', rateType: 'single', band: '1', aq: 3000, start: '2029-04-09' };
  const r = priceMeter(m, [book], { terms: [12] });
  assert.equal(r.options.length, 0);
  assert.match(r.missing[0].reason, /after the latest start this book quotes \(30\/11\/2027\)/);
});

// Corona Energy MHHS book (the 2 Dec 2026 layout, distributor 14, with synthetic rates: real supplier prices stay
// out of this repo): priced by line loss factor
// (-> connection type and band) and SSC (-> rate structure), with Troo's uplift on top of base rates.
test('Corona: LLF and SSC pick the right rows; uplift added on top', () => {
  const { priceMeter } = require('../functions-src/lib/matrix');
  const book = JSON.parse(require('fs').readFileSync(require('path').join(__dirname, 'fixtures/corona_14_sample.json'), 'utf8'));
  const base = { id: '1', fuel: 'E', region: '14', profile: '03', rateType: 'single', band: null, aq: 30000, dayShare: null, kva: null,
    start: '2027-01-15', current: null, llf: '107', ssc: '0188', rateTypeKnown: true };
  const opts = { terms: [12, 24], caps: { 'Corona Energy': { comms: 1.5, fail: [] } }, today: '2026-12-02' };
  const r = priceMeter(base, [book], opts);
  assert.deepEqual(r.missing, []);
  assert.ok(r.options.every((o) => /Two Rate$/.test(o.product)), 'SSC 0188 is two rate');
  const o12 = r.options.find((o) => o.term === 12);
  assert.equal(o12.rates.day, 23.5);   // 22p base + 1.5p uplift
  assert.equal(o12.rates.night, 16.5);
  assert.equal(o12.annual, Math.round((30000 * 0.75 * 23.5 / 100 + 30000 * 0.25 * 16.5 / 100 + 50 * 3.65) * 100) / 100);
  // no SSC: falls back to the meter type
  const single = priceMeter({ ...base, ssc: null, rateType: 'single' }, [book], opts);
  assert.ok(single.options.every((o) => /Unrestricted$/.test(o.product)));
  // no (or an unknown) line loss factor: priced as whole current on the meter's band, as Utility Click does, and said so
  const noLlf = priceMeter({ ...base, llf: null }, [book], opts);
  assert.deepEqual(noLlf.missing, []);
  assert.ok(noLlf.options.length && noLlf.options.every((o) => /whole current band 1/.test(o.assumed)));
  assert.match(priceMeter({ ...base, llf: '999' }, [book], opts).options[0].assumed, /isn't in Corona's lookup/);
  assert.equal(priceMeter({ ...base, llf: null, band: '3' }, [book], opts).options.length, 0, 'sample has band 1 rows only');
  assert.equal(r.options[0].assumed, null);
  // LLF 011 is domestic aggregated (DAD): none of the sample's whole-current rows fit
  assert.equal(priceMeter({ ...base, llf: '011' }, [book], opts).options.length, 0);
});
