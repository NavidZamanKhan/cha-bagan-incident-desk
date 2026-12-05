import type { ConfigChange } from "../../lib/story.ts";
import { EMPTY, shortField } from "../../lib/format.ts";

/** The dark "what changed" panel: old value crossed out, new value big. */
export function ConfigDiff({ changes }: { changes: ConfigChange[] }) {
  const entity = changes[0]?.entity;
  const refs = [...new Set(changes.map((c) => c.changeRef).filter(Boolean))];

  return (
    <div className="rounded-2xl bg-ink px-6 py-5 text-ink-foreground">
      <p className="mb-3 text-sm text-ink-muted">
        <code className="font-mono">{entity}</code>
        {refs.length ? <> changed in <code className="font-mono">{refs.join(", ")}</code></> : null}
      </p>
      <dl className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        {changes.map((c) => (
          <div key={`${c.entity}:${c.field}`}>
            <dt className="text-sm text-ink-muted" title={c.field}>{shortField(c.field)}</dt>
            <dd className="m-0 text-4xl leading-tight font-extrabold tabular-nums sm:text-[44px]">
              <span className="text-ink-muted line-through">{c.previous ?? EMPTY}</span>
              <span aria-hidden> › </span>
              <span className="sr-only"> changed to </span>
              {c.current ?? EMPTY}
            </dd>
          </div>
        ))}
      </dl>
    </div>
  );
}
