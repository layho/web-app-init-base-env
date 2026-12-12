import test from 'node:test'
import assert from 'node:assert/strict'
import { invalidateApiReads } from './api-read-cache.mjs'

test('write invalidates every same-session paged read and leaves other scopes alone', () => {
  const root = 'https://app.example\0admin-session\0/api/v1/development-tasks'
  const paged = root + '?limit=100&offset=0'
  const next = root + '?limit=100&offset=100&generation=g1'
  const otherRoute = 'https://app.example\0admin-session\0/api/release-notes'
  const otherSession = 'https://app.example\0other-session\0/api/v1/development-tasks?limit=100'
  const cache = new Map([[root, {}], [paged, {}], [next, {}], [otherRoute, {}], [otherSession, {}]])
  const flights = new Map([[paged, Promise.resolve()], [next, Promise.resolve()], [otherSession, Promise.resolve()]])
  const epochs = new Map([[root, 4], [paged, 2], [next, 7], [otherSession, 3]])

  invalidateApiReads('/api/v1/development-tasks', 'admin-session', 'https://app.example', cache, flights, epochs)

  assert.equal(cache.has(root), false)
  assert.equal(cache.has(paged), false)
  assert.equal(cache.has(next), false)
  assert.equal(flights.has(paged), false)
  assert.equal(flights.has(next), false)
  assert.equal(epochs.get(root), 5)
  assert.equal(epochs.get(paged), 3)
  assert.equal(epochs.get(next), 8)
  assert.equal(cache.has(otherRoute), true)
  assert.equal(cache.has(otherSession), true)
  assert.equal(flights.has(otherSession), true)
  assert.equal(epochs.get(otherSession), 3)
})
