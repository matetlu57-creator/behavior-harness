import { lazy, Suspense, useState } from "react";
import { ConversationApp } from "./ConversationApp";
const WorkspaceApp = lazy(() => import("./WorkspaceApp"));

export default function App() {
  const [advanced, setAdvanced] = useState(false);
  return (
    <>
      <div hidden={advanced}>
        <ConversationApp onOpenAdvanced={() => setAdvanced(true)} />
      </div>
      {advanced && (
        <Suspense
          fallback={
            <div className="loading" role="status">
              正在加载高级设置…
            </div>
          }
        >
          <WorkspaceApp onReturn={() => setAdvanced(false)} />
        </Suspense>
      )}
    </>
  );
}
