import assert from 'node:assert/strict'
import { test } from 'node:test'
import { buildsDiffer, commitId } from '../src/utils/buildInfo.ts'

test('compare known component versions and commits, including abbreviated SHAs', () => {
  const web = { version: '1.2.3', git_sha: 'abcd1234'.repeat(5) }
  assert.equal(buildsDiffer(web, { ...web, git_sha: 'ABCD123' }), false)
  assert.equal(buildsDiffer(web, { ...web, git_sha: null }), false)
  assert.equal(buildsDiffer(web, { ...web, git_sha: 'abcd1235' }), true)
  assert.equal(buildsDiffer(web, { version: '1.2.4', git_sha: null }), true)
})

test('only build commits can form GitHub links', () => {
  assert.equal(commitId('ABC1234'), 'abc1234')
  for (const value of [undefined, '', 'main', 'd-abcd123-abcd456', 'abc1234/../../', '0'.repeat(41)]) {
    assert.equal(commitId(value), null)
  }
})
