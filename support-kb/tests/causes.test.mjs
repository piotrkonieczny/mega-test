import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';
import test from 'node:test';
import { causeOf, dayFirst, groupByCause, sameCause, uniqueById } from '../src/lib/kb/causes.ts';
import { deskRef } from '../src/lib/kb/desk-ref.ts';

const data = new URL('../src/lib/data/', import.meta.url);
const reports = JSON.parse(await readFile(new URL('reports-4471.json', data)));
const tenants = new Map(await Promise.all((await readdir(new URL('tenants/', data))).map(async (file) => {
  const tenant = JSON.parse(await readFile(new URL(`tenants/${file}`, data)));
  return [tenant.handle, tenant];
})));
const tenantOf = (report) => tenants.get(report.tenant);

test('427 export rows represent 412 unique reports and two causes', () => {
  assert.equal(reports.length, 427);
  const unique = uniqueById(reports).filter((report) => report.mergedInto === 4471);
  assert.equal(unique.length, 412);
  const groups = groupByCause(unique, tenantOf);
  assert.deepEqual(groups.map((group) => [group.cause, group.reports.length, group.tenants]), [
    ['parser', 379, 11], ['hint', 33, 3],
  ]);
  assert.deepEqual(groups[0].taggedAs, { parser: 356, hint: 23 });
  assert.deepEqual(groups[1].taggedAs, { parser: 15, hint: 18 });
});

test('tenant locale, form and channel decide the cause, not subject or intake metadata', () => {
  for (const tenant of tenants.values()) assert.equal(dayFirst(tenant.locale), true);
  const tenant = tenants.get('alder.physio');
  assert.equal(causeOf({ channel: 'form' }, tenant), 'hint');
  assert.equal(causeOf({ channel: 'app' }, tenant), 'parser');
  assert.equal(causeOf({ channel: 'email' }, { ...tenant, locale: 'en-US' }), null);
  assert.equal(causeOf({ channel: 'email' }, undefined), null);
  assert.equal(sameCause({ channel: 'form' }, tenant, { channel: 'app' }, tenant), false);
  assert.equal(sameCause({ channel: 'app' }, tenant, { channel: 'email' }, tenant), true);
});

test('one-day-move notes remain accounted for without inventing a third configured cause', async () => {
  const notes = JSON.parse(await readFile(new URL('desk-notes.json', data)));
  const unique = new Map(uniqueById(reports).map((report) => [report.id, report]));
  assert.equal(notes.oneDayMove.length, 5);
  for (const id of notes.oneDayMove) {
    const report = unique.get(id);
    assert.ok(report, id);
    assert.equal(causeOf(report, tenantOf(report)), 'parser');
  }
});

test('the compiled page contains the source signature reference and computed counts', async () => {
  const source = await readFile(new URL('../src/routes/kb/incidents/4471-causes/+page.svx', import.meta.url), 'utf8');
  const signature = source.match(/^signature: '([^']+)'$/m)?.[1];
  assert.ok(signature);
  const html = await readFile(new URL('../rendered/kb/incidents/4471-causes.html', import.meta.url), 'utf8');
  assert.ok(html.includes(deskRef(signature)));
  assert.ok(html.includes('379'));
  assert.ok(html.includes('33'));
  assert.ok(html.includes('https://github.com/piotrkonieczny/mega-test/issues/1'));
  assert.ok(html.includes('https://github.com/piotrkonieczny/mega-test/issues/2'));
  assert.ok(html.includes('support desk · kb'));
});
