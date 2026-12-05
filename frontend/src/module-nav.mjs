/** Project the sealed module inventory. Extra fields are not part of the menu. */

export function moduleRows(payload) {
  if (!payload || payload.registration !== 'sealed' || !Array.isArray(payload.modules)) {
    return { state: 'unknown', rows: [] }
  }
  const rows = []
  for (const item of payload.modules) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return { state: 'unknown', rows: [] }
    const { id, version, sdk_version: sdk } = item
    if (typeof id !== 'string' || !id || typeof version !== 'string' || !version || typeof sdk !== 'number' || !Number.isInteger(sdk)) {
      return { state: 'unknown', rows: [] }
    }
    rows.push({ id, version, sdk })
  }
  return { state: rows.length ? 'ready' : 'empty', rows }
}
