export interface ManualReferenceFloor {
  key: string
  floor: number | null | undefined
}

/** Manual floors supplement or override automatic quality floors. Never drop
 *  an unfinished row silently: the preview must describe what the admin entered. */
export function referenceFloors(rows: ManualReferenceFloor[]): Record<string, number> {
  const floors = new Map<string, number>()
  for (const row of rows) {
    const key = row.key.trim()
    if (!key || row.floor == null) throw new Error('incompleteFloor')
    if (!Number.isFinite(row.floor)) throw new Error('invalidFloor')
    if (floors.has(key)) throw new Error('duplicateFloor')
    floors.set(key, row.floor)
  }
  return Object.fromEntries(floors)
}
