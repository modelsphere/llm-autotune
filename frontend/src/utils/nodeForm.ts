import type { Machine } from '../api/client'

const sshFields = ['host', 'ssh_user', 'ssh_port', 'data_host', 'nccl_ifname'] as const
const sharedFields = ['pool_id', 'gpu_count', 'notes'] as const
type NodeForm = Pick<Machine, 'name' | 'driver' | 'node_selector' | typeof sshFields[number]
  | 'gpu_count' | 'notes'> & { pool_id: number | null }

/** Cluster, driver and GPU type are inherited. PATCH only fields the admin changed
 *  so editing a note cannot overwrite refreshed capacity or move the node back. */
export function nodePayload(form: NodeForm, original: Machine | null, lease: boolean) {
  const fields = form.driver === 'k8s'
    ? [...sharedFields, 'node_selector'] as const
    : [...sharedFields, ...sshFields] as const
  const payload: Record<string, unknown> = original ? {} : { name: form.name.trim(), lease }
  for (const key of fields) {
    if (!original || form[key] !== original[key]) payload[key] = form[key]
  }
  return payload
}
