const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(path.join(__dirname, '../t5gweb/static/js/table.js'), 'utf8')

function setup () {
  const $ = function () { return { ready: function () {} } }
  const context = vm.createContext({ $, document: {} })
  vm.runInContext(source, context)
  return context
}

const card = {
  daily_telco: true,
  status_summary: '*Status*: <b>fixed</b> in https://example.com/fix?a=1&b=2',
  status_signature: '*Last Update/Status Check*: {{2026-12-14}} Jane Doe'
}

test('viewers see the escaped summary with clickable links and the signature', function () {
  const html = setup().statusSummarySection(card, false, false)
  assert.match(html, /\*Status\*: &lt;b&gt;fixed&lt;\/b&gt;/)
  assert.match(html, /<a href="https:\/\/example.com\/fix\?a=1&amp;b=2" target="_blank">/)
  assert.match(html, /Last Update\/Status Check: 2026-12-14 Jane Doe/)
  assert.doesNotMatch(html, /<textarea/)
})

test('viewers are told when there is no summary', function () {
  const html = setup().statusSummarySection({ crit_sit: true, status_summary: '' }, false, false)
  assert.match(html, /No status summary/)
})

test('editors get the escaped summary in a textarea and a disabled Publish button', function () {
  const html = setup().statusSummarySection(card, true, false)
  assert.match(html, /<textarea class="form-control status-summary-input" rows="12">\*Status\*: &lt;b&gt;/)
  assert.match(html, /<button type="button" class="btn btn-primary status-summary-publish" disabled>/)
  assert.match(html, /Last Update\/Status Check: 2026-12-14 Jane Doe/)
})

test('editors start from the template when there is no summary', function () {
  const html = setup().statusSummarySection({ escalated: true, status_summary: null }, true, false)
  assert.match(html, /\*Sponsor\*: \n\n\*Status\*: \n\n\*Goal Line\*: /)
  assert.match(html, /\*LE\*: <\/textarea>/)
})

test('in read-only mode the textarea is disabled and editors are told why', function () {
  const html = setup().statusSummarySection(card, true, true)
  assert.match(html, /<textarea [^>]* disabled>/)
  assert.match(html, /Dashboard is in read-only mode/)
})

test('only prio-list, potential escalation, daily list and crit sit cards have the section', function () {
  const { statusSummarySection } = setup()
  for (const flag of ['escalated', 'potential_escalation', 'daily_telco', 'crit_sit']) {
    assert.match(statusSummarySection({ [flag]: true }, true, false), /Status Summary/)
  }
  const other = { escalated: false, potential_escalation: false, daily_telco: false, crit_sit: false }
  assert.equal(statusSummarySection(other, true, false), '')
})

test('signatures are shown without the Jira markup', function () {
  const { plainSignature } = setup()
  assert.equal(plainSignature('{*}Last Update/Status Check{*}: {{2026-12-11}} John Smith'), 'Last Update/Status Check: 2026-12-11 John Smith')
  assert.equal(plainSignature(null), '')
})
