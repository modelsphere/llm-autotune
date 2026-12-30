import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  activeAgents, agentKey, agentParams, workspaceAgent, configOptions, findHandoff, handoffKey, invalidParam, isFinal, jobStatusKey, paramDefaults,
  canIssueWorkspaceToken, checkProgress, hostedAgentNotice, messageDraft, messageKinds, messageThread, messageTooLong, validWorkspaceId, workspaceEvents,
  showFinalChoiceGuide, workspacePlacement, workspaceRecipe, workspaceUsage, workspaceWaitReason,
} from '../src/utils/workspace.ts'

test('active versions stay distinct and each version gets only its own defaults', () => {
  const v1 = { kind: 'a', version: '1', status: 'active', params_schema: {
    required: ['mode'], properties: {
      flag: { type: 'boolean', default: false }, rounds: { type: 'integer', default: 0, minimum: 0 },
      mode: { enum: ['auto', 'once'] },
    },
  } }
  const v2 = { kind: 'a', version: '2', status: 'active' }
  assert.deepEqual(activeAgents([v1, v2, { ...v2, version: '3', status: 'archived' }]).map(agentKey),
    ['a@2', 'a@1'])
  assert.deepEqual(paramDefaults(v1), { flag: false, rounds: 0 })
  assert.deepEqual(paramDefaults(v2), {})
  assert.equal(invalidParam(v1, {}), 'mode')
  assert.equal(invalidParam(v1, { mode: 'auto', rounds: 1.2 }), 'rounds')
  assert.equal(invalidParam(v1, { mode: 'once', rounds: -1 }), 'rounds')
  assert.equal(invalidParam(v1, { mode: 'once', rounds: 0, flag: false }), undefined)
})

test('closed agent parameters reject undeclared or invalid JSON values before enrollment', () => {
  const agent = { params_schema: { properties: {
    flag: { type: 'boolean', default: true }, mode: { enum: [false, 0, 'fast'] },
    label: { maxLength: 1 }, free: {}, constructor: { type: 'string' },
  } } }
  assert.equal(invalidParam(agent, { flag: false, mode: 0, label: '🚀' }), undefined)
  assert.equal(invalidParam(agent, { mode: '0' }), 'mode')
  assert.equal(invalidParam(agent, { flag: null }), 'flag')
  assert.equal(invalidParam(agent, { extra: true }), 'extra')
  assert.equal(invalidParam(agent, { toString: 'forged' }), 'toString')
  assert.equal(invalidParam(agent, JSON.parse('{"__proto__":true}')), '__proto__')
  assert.equal(invalidParam(agent, { label: 'two' }), 'label')
  for (const free of [{}, [], null, 'a\0b', '$(API)', 'x'.repeat(1025), Infinity]) {
    assert.equal(invalidParam(agent, { free }), 'free')
  }
})

test('site default pins a specific version and instance values without mutating other choices', () => {
  const hosted = { kind: 'winner', version: '1.0', status: 'active', hosting: 'hosted',
    params_schema: { properties: {
      enabled: { default: true }, rounds: { default: 4 }, mode: { default: 'fast' },
    } },
  }
  const newer = { ...hosted, version: '2.0' }
  const builtin = { ...hosted, kind: 'tuning-agent' }
  const active = activeAgents([hosted, newer, builtin])
  const site = { kind: hosted.kind, version: hosted.version, params: { enabled: false, rounds: 0 } }
  assert.equal(workspaceAgent(active, site), hosted)
  const edited = agentParams(hosted, site)
  assert.deepEqual(edited, { enabled: false, rounds: 0, mode: 'fast' })
  edited.rounds = 9
  assert.equal(agentParams(hosted, site).rounds, 0)
  assert.deepEqual(agentParams(newer, site), { enabled: true, rounds: 4, mode: 'fast' })
  assert.deepEqual(agentParams(builtin, site), { enabled: true, rounds: 4, mode: 'fast' })
  assert.equal(workspaceAgent([builtin, newer], site), undefined)
  const imported = { ...builtin, version: '3', exclude_from_auto: true }
  assert.equal(workspaceAgent([imported, ...active]), builtin)
  assert.equal(workspaceAgent([imported]), undefined)
  assert.equal(workspaceAgent([imported], imported), imported)
  assert.equal(workspaceAgent(active, null), builtin)
  assert.equal(workspaceAgent(active), builtin)
})

test('an entry requires a declared final and successful remeasurement', () => {
  assert.equal(isFinal({ declared: 'best', final_check: { status: 'passed' } }), false)
  assert.equal(isFinal({ declared: 'final', final_check: { status: 'running' } }), false)
  assert.equal(isFinal({ declared: 'final', final_check: { status: 'passed' } }), true)
})

test('download only the selected recipe, keeping inputs and digest separate from file fingerprints', () => {
  const config = { id: '9', actor: 'alice', measurements: [{ run: 3 }], document: {
    engine: 'sglang', chart: { name: 'sglang', version: '>=0.8' },
    values: { model: { gpus: '2' }, extraArgs: ['--tp=2'] },
    inputs: [{ path: 'model.name' }], image: { digest: 'sha256:abc' },
    files: [{ path: '/opt/table', sha256: 'abc' }],
  } }
  const { engine, chart, values, inputs } = config.document
  assert.deepEqual(workspaceRecipe(config, '9'), { engine, chart, values, inputs, image_digest: 'sha256:abc' })
  assert.equal(workspaceRecipe(config, '8'), undefined)
  assert.equal(workspaceRecipe({ id: '9', document: { ...config.document, files: null } }, '9'), undefined)
})

test('only a queued job with visible earlier attempts is identified as a retry', () => {
  assert.equal(jobStatusKey({ status: 'queued' }), 'queued')
  assert.equal(jobStatusKey({ status: 'queued', runs: [] }), 'queued')
  assert.equal(jobStatusKey({ status: 'queued', runs: ['17'] }), 'requeued')
  assert.equal(jobStatusKey({ status: 'failed', runs: ['17'] }), 'failed')
  assert.equal(jobStatusKey({ status: 'new_stage', runs: ['17'] }), 'new_stage')
})

test('only an external workspace owner can manually issue a token before stopping', () => {
  const ws = { agent: { hosting: 'external' }, owner: 'alice', status: 'running' }
  assert.equal(canIssueWorkspaceToken(ws, 'alice'), true)
  assert.equal(canIssueWorkspaceToken(ws, 'admin'), false)
  assert.equal(canIssueWorkspaceToken({}, undefined), false)
  for (const patch of [{ agent: { hosting: 'hosted' } }, { status: 'stopped' },
    { status: 'stopping' }, { isolated: true, hands_off: true }]) {
    assert.equal(canIssueWorkspaceToken({ ...ws, ...patch }, 'alice'), false)
  }
})

test('the final choice guide is for ordinary running workspace owners and admins', () => {
  const ws = { owner: 'alice', status: 'running' }
  const owner = { username: 'alice', role: 'user' }
  const admin = { username: 'admin', role: 'admin' }
  assert.equal(showFinalChoiceGuide(ws, owner), true)
  assert.equal(showFinalChoiceGuide(ws, admin), true)
  assert.equal(showFinalChoiceGuide(ws, { ...owner, username: 'bob' }), false)
  assert.equal(showFinalChoiceGuide(ws, { ...owner, role: 'contestant' }), false)
  assert.equal(showFinalChoiceGuide(ws, null), false)
  for (const patch of [{ isolated: true }, { hands_off: true }, { isolated: true, hands_off: true },
    { status: 'waiting' }, { status: 'paused' }, { status: 'stopping' }, { status: 'stopped' }]) {
    for (const viewer of [owner, admin]) {
      assert.equal(showFinalChoiceGuide({ ...ws, ...patch }, viewer), false)
    }
  }
})

test('message defaults favor questions and respect declared capabilities', () => {
  assert.deepEqual(messageKinds(['steer', 'ask', 'query', 'review']), ['query', 'steer', 'review'])
  assert.deepEqual(messageKinds(['steer', 'ask']), ['steer'])
  assert.deepEqual(messageKinds(['review']), ['review'])
  assert.deepEqual(messageKinds(), [])
  assert.deepEqual(messageKinds(null), [])
})

test('the event delivery limit counts Unicode code points and preserves line breaks', () => {
  const limit = '🧪'.repeat(3997) + '\n中a'
  assert.equal(messageTooLong(' ' + limit + ' '), false)
  assert.equal(messageTooLong(limit + '文'), true)
  assert.equal(messageTooLong('x'.repeat(4001)), true)
})

test('verification progress distinguishes the latest attempt from the official final', () => {
  const check = (job, status) => ({ final_check: { job, status } })
  const ok = { ...check('9007199254740992', 'passed'), declared: 'final' }
  const stale = check('70', 'failed')
  const failed = check('9007199254740993', 'failed')
  const pending = [check('10', 'running'), check('11', 'running')]
  assert.deepEqual(checkProgress([{}, ok, stale]), [])
  assert.deepEqual(checkProgress([failed, ok, stale]), [failed])
  assert.deepEqual(checkProgress([failed, ...pending, ok]), pending)
  assert.deepEqual(checkProgress([{}, { final_check: null }]), [])
  assert.equal(isFinal(ok), true)
})

test('a pending answer cannot become a steering message when its question closes', () => {
  const ask = { id: '3', kind: 'ask', status: 'open' }
  assert.deepEqual(messageDraft('steer', ' yes ', '3', [ask]),
    { kind: 'answer', in_reply_to: '3', text: 'yes' })
  for (const messages of [[], [{ ...ask, status: 'answered' }], [{ ...ask, kind: 'query' }]]) {
    assert.equal(messageDraft('steer', 'yes', '3', messages), undefined)
  }
  assert.equal(messageDraft('', 'yes', '', []), undefined)
  assert.equal(messageDraft('steer', '    ', '', []), undefined)
  assert.deepEqual(messageDraft('review', 'check', '', []), { kind: 'review', text: 'check' })
})

test('blocking questions precede open questions and the latest messages', () => {
  const messages = [
    { id: '1', kind: 'ask', status: 'open', blocking: true },
    { id: '2', kind: 'ask', status: 'answered', blocking: true },
    { id: '3', kind: 'ask', status: 'open' },
    { id: '4', kind: 'notice' },
    { id: '5', kind: 'query', status: 'open' },
  ]
  assert.deepEqual(messageThread(messages).map(m => m.id), ['1', '3', '5', '4', '2'])
  assert.equal(messages[0].id, '1')
})

test('long workspace histories include the last decision and refresh only newer events', async () => {
  const source = Array.from({ length: 1203 }, (_, n) => ({ id: String(n + 1) }))
  const cursors = []
  const read = async after => {
    cursors.push(after)
    const start = Number(after ?? 0)
    const items = source.slice(start, start + 1000)
    return { items, next_cursor: source.length > start + 1000 ? items.at(-1).id : null }
  }
  const initial = await workspaceEvents(read)
  assert.deepEqual(cursors, [undefined, '1000'])
  assert.deepEqual(initial, [...source].reverse())
  source.push({ id: '1204', kind: 'agent.final' })
  assert.deepEqual(await workspaceEvents(read, initial[0].id), [source.at(-1)])
  assert.deepEqual(await workspaceEvents(read, '1204'), [])
  assert.deepEqual(cursors.slice(2), ['1203', '1204'])
})

test('a failed page cannot advance the last displayed event cursor', async () => {
  const page = async after => {
    if (after === '20') throw new Error('try again')
    return { items: [{ id: '20' }], next_cursor: '20' }
  }
  await assert.rejects(workspaceEvents(page, '17'), /try again/)
})

test('workspace wait messages distinguish exclusivity, capacity and queue order', () => {
  const t = key => key
  assert.equal(workspaceWaitReason('exclusive node access required', t), 'workspaces.waitExclusive')
  assert.equal(workspaceWaitReason('insufficient unreserved cards', t), 'workspaces.waitCards')
  assert.equal(workspaceWaitReason('waiting for an earlier request', t), 'workspaces.waitEarlier')
  assert.equal(workspaceWaitReason('busy', t), 'workspaces.waitBusy')
  assert.equal(workspaceWaitReason('GPU type changed', t), 'GPU type changed')
})

test('allocation lifecycle never shows historical blockers or released cards as current', () => {
  const waiting = { status: 'waiting', blockers: { alpha: 'busy', beta: 'GPU type changed' } }
  assert.deepEqual(workspacePlacement(waiting).blockers, Object.entries(waiting.blockers))
  const held = { ...waiting, status: 'held', pool_id: 2, cards: { alpha: [0, 1], gamma: [2, 3] } }
  assert.deepEqual(workspacePlacement(held), {
    status: 'held', pool: 2, blockers: [],
    assigned: [{ node: 'alpha', count: 2 }, { node: 'gamma', count: 2 }],
  })
  assert.deepEqual(workspacePlacement({ ...held, status: 'released' }), {
    status: 'released', pool: null, blockers: [], assigned: [],
  })
  assert.deepEqual(workspacePlacement({ status: 'held', cards: { cpu: [] } }).assigned,
    [{ node: 'cpu', count: 0 }])
  assert.equal(workspacePlacement(null).status, undefined)
})

test('handoffs survive track rename and ignore reused slugs, other evidence and failed retries', () => {
  const target = { track: 'new', track_id: 2 }
  const sent = { id: '8', status: 'done', evidence: { workspace: { id: '1', result: '4' } },
    to: { track: { slug: 'old' } }, outcome: { entry: '13', track_id: 2 } }
  const failed = { ...sent, id: '9', status: 'failed', to: { track: { slug: 'new', track_id: 2 } }, outcome: null }
  assert.equal(findHandoff([failed, sent], '1', '4', target), sent)
  assert.equal(findHandoff([sent], '1', '5', target), undefined)
  assert.equal(findHandoff([sent], '1', '4', { track: 'old', track_id: 3 }), undefined)
  const key = handoffKey('1', '4', target)
  assert.equal(key, handoffKey('1', '4', { track: 'old', track_id: 2 }))
  assert.notEqual(key, handoffKey('1', '4', target, failed))
})

test('a budget outcome explains the exhausted limit and preserves actual usage', () => {
  const grant = { llm: { tokens: 4096, cost_usd: 0.0005 },
    used: { llm_tokens: 4150, llm_cost_usd: 0.0003 } }
  const ws = { status: 'stopped', outcome: 'budget', grant }
  assert.deepEqual(workspaceUsage(ws), {
    tokens: '4,150 / 4,096', cost: '$0.0003 / $0.0005', notice: 'tokenBudgetReached',
  })
  assert.equal(workspaceUsage({ ...ws, status: 'running' }).notice, '')
  assert.equal(workspaceUsage({ ...ws, outcome: 'completed' }).notice, '')
  grant.used = { llm_tokens: 260, llm_cost_usd: 0.0006 }
  assert.deepEqual(workspaceUsage(ws), {
    tokens: '260 / 4,096', cost: '$0.0006 / $0.0005', notice: 'costBudgetReached',
  })
})

test('missing usage stays distinct from zero cost and an absent limit', () => {
  const stop = { status: 'stopped', outcome: 'missing_llm_usage' }
  assert.deepEqual(workspaceUsage({ ...stop, grant: { llm: { tokens: 10, cost_usd: 0.00001 } } }),
    { tokens: '— / 10', cost: '— / $0.00001', notice: 'missingUsage' })
  assert.deepEqual(workspaceUsage({ grant: { llm: { cost_usd: 2 }, used: { llm_cost_usd: 0 } } }),
    { tokens: '', cost: '$0.00 / $2.00', notice: '' })
  assert.deepEqual(workspaceUsage({ grant: { used: { llm_tokens: 2000, llm_cost_usd: null } } }),
    { tokens: '2,000', cost: '', notice: '' })
  assert.deepEqual(workspaceUsage({ grant: { used: { llm_tokens: 2000 } } }),
    { tokens: '2,000', cost: '', notice: '' })
})

test('workspace target and config IDs are positive decimal references', () => {
  for (const value of ['1', ' 42 ', '9007199254740993']) assert.ok(validWorkspaceId(value))
  for (const value of ['0', '000', '-1', '1.2', '1e3', 'NaN', '', 'name', '4 2']) {
    assert.equal(validWorkspaceId(value), false)
  }
})

test('the model picker deduplicates config IDs and drops raw input fields', () => {
  const row = { id: '12', document: {
    model: 'model', engine: 'vLLM', cards: 2, card_type: 'RTX3090', inputs: { secret: 'private' },
  } }
  assert.deepEqual(configOptions([row, row, { id: '15', document: {} }]), [
    { id: '12', label: '#12 · model · vLLM · 2 × RTX3090' },
    { id: '15', label: '#15' },
  ])
})

test('time the active gate, not a previous run, queue or benchmark', async () => {
  const { gateStart } = await import('../src/utils/workspace.ts')
  const start = '2026-12-27T19:10:00Z'
  const gate = { step: 'gate', status: 'running', started_at: start }
  assert.equal(gateStart({ status: 'gating', steps: [gate] }), start)
  assert.equal(gateStart({ status: 'releasing', steps: [gate] }), undefined)
  assert.equal(gateStart({ status: 'gating', steps: [{ ...gate, ended_at: start }] }), undefined)
  assert.equal(gateStart({ status: 'gating', steps: [{ ...gate, status: 'done' }] }), undefined)
  assert.equal(gateStart({ status: 'gating' }), undefined)
})

test('hosted startup distinguishes applying, pod readiness and first agent heartbeat', () => {
  const agent = { hosting: 'hosted', pod: { applied: true, name: 'private-pod' } }
  const ws = { status: 'ready', brief: { status: 'drafting' }, agent }
  const observe = (pod, fields = {}) => hostedAgentNotice({
    ...ws, agent: { ...agent, pod: { ...agent.pod, pod }, ...fields },
  })
  const pending = { phase: 'Pending', ready: false }
  const ready = { phase: 'Running', ready: true }
  assert.equal(observe(null).key, 'agentFirstHeartbeat')
  assert.deepEqual(observe(pending), { key: 'agentPending', type: 'info' })
  assert.equal(observe({ ...ready, ready: false }).key, 'agentNotReady')
  assert.equal(observe(ready).key, 'agentFirstHeartbeat')
  assert.equal(observe(ready, { last_heartbeat: '2026-12-27T01:00Z' }), undefined)
  assert.equal(hostedAgentNotice({ status: 'running', agent }).key, 'agentFirstHeartbeat')
  assert.equal(hostedAgentNotice({ status: 'waiting', brief: { status: 'confirmed' }, agent }).key,
    'agentFirstHeartbeat')
  for (const patch of [{ brief: undefined }, { brief: { status: 'waiting_for_user' } },
    { agent: { hosting: 'external' } }, { hands_off: true }, { status: 'waiting' },
    { status: 'draft' }, { status: 'paused' }, { status: 'stopped' }]) {
    assert.equal(hostedAgentNotice({ ...ws, ...patch }), undefined)
  }
})

test('hosting notices use bounded categories and omit raw cluster details', () => {
  function notice(waiting, error = '') {
    const pod = { error, pod: { phase: 'Pending', ready: false, waiting, node: 'private-node' } }
    return hostedAgentNotice({ status: 'running', agent: { hosting: 'hosted', pod } })
  }
  assert.deepEqual(notice('private reason'), { key: 'agentPending', type: 'info' })
  assert.deepEqual(notice('ImagePullBackOff', 'private error'), { key: 'podError', type: 'error' })
  for (const [waiting, key] of Object.entries({
    ImagePullBackOff: 'agentImageWait', ErrImagePull: 'agentImageWait',
    CrashLoopBackOff: 'agentRestartWait', CreateContainerConfigError: 'agentSetupWait',
  })) assert.deepEqual(notice(waiting), { key, type: 'warning' })
})
