import { shortDay } from "./format";

/** When the data was last refreshed: the site reads a daily snapshot, so say how fresh it is.
 * The pipeline keeps dates in UTC; the build time is shown in the visitor's own time zone, so
 * an evening rerun in California doesn't read as "tomorrow" (Dec 6). */
export function AsOf({ date, builtAt }: { date?: string | null; builtAt?: string | null }) {
  const built = builtAt ? new Date(builtAt) : null;
  if (built && !Number.isNaN(built.getTime())) {
    const when = built.toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
    return <p className="status">Updated {when}; it refreshes every morning.</p>;
  }
  if (!date) return null;
  return <p className="status">Data as of {shortDay(date.slice(0, 10))}; it refreshes every morning.</p>;
}

export function Status({ loading, error, what }: { loading: boolean; error: string | null; what: string }) {
  if (error) {
    return (
      <p className="status status-error" role="alert">
        Couldn't load {what}: {error}. Reload the page to try again.
      </p>
    );
  }
  if (loading) return <p className="status" aria-live="polite">Loading {what}…</p>;
  return null;
}
