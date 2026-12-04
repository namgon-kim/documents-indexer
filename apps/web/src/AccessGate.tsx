// The one place that decides whether the screens may show what they hold (contract 4.9: everything on them was
// read under a request context). Every screen that depends on the requester's access is rendered inside it.
import { Fragment } from "react";
import type { ReactNode } from "react";
import type { RequesterView } from "./api";
import { Pending } from "./Pending";

// Who the screens' data was read for: the same across token renewals of one user, another after a change of user.
export function identityOf(requester: RequesterView): string {
  return JSON.stringify([requester.actor.user_id, requester.actor.role, requester.collection_ids ?? null,
    [...requester.permissions].sort()]);
}

// `confirmed`: the requester was read with the current session. Until then nothing of the screens is shown (they
// stay mounted, hidden, so a renewal of the same user's token keeps what they hold). A change of `identity` mounts
// them afresh in the same render, so data read for another requester is never drawn and late responses of it are
// written into components that no longer exist.
export function AccessGate({ confirmed, identity, children }: {
  confirmed: boolean; identity: string; children: ReactNode;
}) {
  return <>
    {!confirmed && <section className="card"><Pending title="요청 문맥을 확인하는 중입니다" detail="이 사용자에게 보여 줄 수 있는 내용인지 확인한 뒤 화면을 엽니다."/></section>}
    <div hidden={!confirmed} data-access={confirmed ? "confirmed" : "pending"}>
      <Fragment key={identity}>{children}</Fragment>
    </div>
  </>;
}

// Data an app-level screen keeps with the session it was read for: shown only for that same session.
export function forSession<T>(held: { session: unknown; value: T } | undefined, session: unknown, empty: T): T {
  return held && held.session === session ? held.value : empty;
}
