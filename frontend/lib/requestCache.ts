/** Shares one in-flight request per key; nothing is kept after it settles. Never persists health responses. */
export class RequestCache {
  private pending = new Map<string, Promise<unknown>>();

  /** Forget in-flight requests (sign-out, new data): the next read starts a fresh request. */
  clear() {
    this.pending.clear();
  }

  get<T>(key: string, fetcher: () => Promise<T>): Promise<T> {
    const existing = this.pending.get(key);
    if (existing) return existing as Promise<T>;
    const request = fetcher().finally(() => {
      if (this.pending.get(key) === request) this.pending.delete(key);
    });
    this.pending.set(key, request);
    return request;
  }
}
