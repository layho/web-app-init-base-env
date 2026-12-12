export function invalidateApiReads(path, scope, origin, cache, flights, epochs) {
  const base = `${origin}\0${scope}\0${path}`
  const keys = new Set([...cache.keys(), ...flights.keys(), ...epochs.keys()])
  keys.add(base)
  for (const key of keys) {
    if (key === base || key.startsWith(base + '?')) {
      epochs.set(key, (epochs.get(key) ?? 0) + 1)
      cache.delete(key)
      flights.delete(key)
    }
  }
}
