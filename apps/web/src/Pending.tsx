import type { ReactNode } from "react";

// A wait shown as one in progress: a turning mark, what is being done, and (optionally) what it depends on.
export function Pending({ title, detail, compact = false }: { title: string; detail?: ReactNode; compact?: boolean }) {
  return <div className={"pending" + (compact ? " is-compact" : "")} role="status">
    <span className="pending-mark" aria-hidden="true"/>
    <div className="pending-text"><strong>{title}</strong>{detail && <p>{detail}</p>}</div>
  </div>;
}
