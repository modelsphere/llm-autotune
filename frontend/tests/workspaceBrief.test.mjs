import assert from 'node:assert/strict'
import { test } from 'node:test'
import { briefRevision, planIssue, planLimit, supportsBrief, updatePlan } from '../src/utils/workspaceBrief.ts'

const ready = { status: 'ready', agent: { capabilities: ['brief'] } }
const submitted = {
  status: 'waiting_for_user', plan: 'Start from #1.', questions: [], search_datasets: ['validation'],
  levers: { concurrency: { allowed: false } },
}

test('only an interactive ready workspace with a capable agent offers a plan', () => {
  assert(supportsBrief(ready))
  for (const ws of [null, {}, { status: 'ready' }, { ...ready, hands_off: true },
    { ...ready, status: 'waiting' }, { ...ready, agent: { capabilities: ['query'] } }]) {
    assert(!supportsBrief(ws))
  }
})

test('refresh keeps the edited plan and detects a new plan or revised scope', () => {
  const edit = updatePlan(submitted, 'First verify #1.')
  assert.equal(edit.plan, 'First verify #1.')
  assert.equal(edit.source, briefRevision(submitted))
  assert.equal(updatePlan(submitted, submitted.plan), undefined)
  assert.equal(planIssue(structuredClone(submitted), edit), undefined)
  for (const patch of [{ plan: 'New plan' }, { search_datasets: ['other'] },
    { levers: {} }, { status: 'drafting' }]) {
    assert.equal(planIssue({ ...submitted, ...patch }, edit), 'planChanged')
  }
  assert.equal(planIssue(submitted, updatePlan(submitted, '  ')), 'emptyPlan')
})

test('blocking questions need an answer even during drafting', () => {
  assert.equal(planIssue(null), undefined)
  const drafting = { ...submitted, status: 'drafting', plan: '' }
  for (const brief of [drafting, submitted]) {
    assert.equal(planIssue({ ...brief, questions: [{ id: '7', blocking: true }] }), 'planQuestions')
    assert.equal(planIssue({ ...brief, questions: [{ id: '7' }] }), undefined)
    assert.equal(planIssue(brief), undefined)
  }
})

test('a planning limit allows a direct start, exhausting the whole budget prevents it', () => {
  const draft = { ...submitted, status: 'drafting', plan: '' }
  const make = (status, tokens_used = 10) => ({ ...draft, inference: { status, tokens_used } })
  assert.equal(planLimit(null), undefined)
  assert.equal(planLimit(draft), undefined)
  assert.equal(planLimit(make('available')), undefined)
  assert.equal(briefRevision(make('available')), briefRevision(make('available', 12)))
  for (const [status, key] of Object.entries({
    expired: 'planExpired', unauthorized: 'planUnauthorized', token_limit: 'planLimit',
  })) {
    const stalled = make(status)
    assert.equal(planLimit(stalled), key)
    assert.notEqual(briefRevision(stalled), briefRevision(draft))
    assert.equal(planIssue(stalled), undefined)
    assert.equal(planIssue({ ...stalled, questions: [{ blocking: true }] }), 'planQuestions')
    assert.equal(planLimit({ ...stalled, ...submitted }), undefined)
  }
  assert.equal(planIssue(make('budget_exhausted')), 'planBudget')
  assert.equal(planIssue({ ...submitted, inference: { status: 'budget_exhausted' } }), 'planBudget')
})
