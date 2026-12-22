import assert from 'node:assert/strict'
import { test } from 'node:test'
import { setCordon, toleratesCordon } from '../src/utils/cordon.ts'

const key = 'node.kubernetes.io/unschedulable'
const exact = key + ':NoSchedule'

test('toggling cordon keeps unrelated tolerations and never duplicates the rule', () => {
  const other = ['other=value:NoSchedule', key + ':NoExecute', key + '=x', key + '-extra'].join(',')
  assert.equal(toleratesCordon(other), false)
  const enabled = setCordon(other, true)
  assert.equal(enabled, other + ',' + exact)
  assert.equal(setCordon(enabled, true), enabled)
  assert.equal(setCordon(enabled, false), other)
})

test('legacy and equivalent rules are reflected and can be cleared together', () => {
  for (const rule of [key, exact, key + '=:NoSchedule', key + ' : NoSchedule']) {
    assert.equal(toleratesCordon(rule), true)
    assert.equal(setCordon(rule, true), rule)
    assert.equal(setCordon(rule + ', ' + exact, false), '')
  }
  assert.equal(setCordon('', true), exact)
  assert.equal(setCordon(exact, false), '')
})
