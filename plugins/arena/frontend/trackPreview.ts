/** One dialog may inspect several tracks or drafts while earlier requests are pending. */
export class TrackPreview<T> {
  data: T | null = null
  error = ''
  pending = false
  private revision = 0

  clear() {
    this.revision++
    this.data = null
    this.error = ''
    this.pending = false
  }

  async load(request: () => Promise<T>, describeError: (error: unknown) => string) {
    this.clear()
    const revision = this.revision
    this.pending = true
    try {
      const result = await request()
      if (this.revision === revision) this.data = result
    } catch (error) {
      if (this.revision === revision) this.error = describeError(error)
    } finally {
      if (this.revision === revision) this.pending = false
    }
  }
}
