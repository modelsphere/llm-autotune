import assert from 'node:assert/strict'
import { test } from 'node:test'
import { briefRevision, planIssue, supportsBrief, updatePlan } from '../src/utils/workspaceBrief.ts'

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
