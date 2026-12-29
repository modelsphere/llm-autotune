import assert from 'node:assert/strict'
import test from 'node:test'
import { nodePayload } from '../src/utils/nodeForm.ts'

const form = {
  name: ' test ', notes: '', driver: 'k8s', cluster_id: 9, gpu_type: 'H100', pool_id: 3,
  gpu_count: 8, node_selector: 'rack=test', host: 'ssh1', ssh_user: 'root', ssh_port: 22,
  data_host: '', nccl_ifname: '',
}

test('manual node creation excludes inherited and hidden fields', () => {
  const common = { name: 'test', notes: '', pool_id: 3, gpu_count: 8 }
  assert.deepEqual(nodePayload(form, null, false), {
    ...common, lease: false, node_selector: 'rack=test',
  })
  assert.deepEqual(nodePayload({ ...form, driver: 'ssh_docker' }, null, true), {
    ...common, lease: true, host: 'ssh1', ssh_user: 'root', ssh_port: 22,
    data_host: '', nccl_ifname: '',
  })
})

test('editing a node sends only changes, leaving zero or refreshed capacity untouched', () => {
  const legacy = { ...form, gpu_count: 0 }
  assert.deepEqual(nodePayload({ ...legacy, notes: 'note' }, legacy, true), { notes: 'note' })
  assert.deepEqual(nodePayload({ ...form, pool_id: 5 }, form, true), { pool_id: 5 })
  assert.deepEqual(nodePayload(form, legacy, true), { gpu_count: 8 })
})
