const cordon = 'node.kubernetes.io/unschedulable'

// Mirror the driver's Exists and empty-value Equal tolerations. A rule
// with another effect or a nonempty value belongs to the operator.
function matchesCordon(rule: string): boolean {
  const [key, effect = ''] = rule.split(':', 2)
  const [name, ...value] = key.split('=')
  return name.trim() === cordon && !value.join('=').trim()
    && (!effect.trim() || effect.trim() === 'NoSchedule')
}

export function toleratesCordon(rules: string): boolean {
  return rules.split(',').some(matchesCordon)
}

export function setCordon(rules: string, enabled: boolean): string {
  if (enabled === toleratesCordon(rules)) return rules
  const other = rules.split(',').filter((rule) => rule.trim() && !matchesCordon(rule))
  if (enabled) other.push(`${cordon}:NoSchedule`)
  return other.join(',')
}
