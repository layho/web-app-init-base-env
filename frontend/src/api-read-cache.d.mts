export function invalidateApiReads(
  path: string,
  scope: string,
  origin: string,
  cache: Map<string, { expires: number; value: unknown }>,
  flights: Map<string, Promise<unknown>>,
  epochs: Map<string, number>,
): void
