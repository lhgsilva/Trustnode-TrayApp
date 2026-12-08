import React, { useCallback, useEffect, useState } from "react";

// A "done" message for the report pages.
//
// 2026-12-07: "the duplication of the schedule is not working". It was
// working - the copy was saved - but the pages report through onNotify, and
// the app only ever showed type "error". "Schedule saved", "Duplicated as
// ...", "Template deleted" and "Regenerating ..." went nowhere, so a success
// and a click that did nothing looked the same. The page that did the work
// now says so itself; it goes away after a few seconds or on a click.
export function useOkNote(holdMs = 7000) {
  const [text, setText] = useState("");
  useEffect(() => {
    if (!text) return undefined;
    const t = setTimeout(() => setText(""), holdMs);
    return () => clearTimeout(t);
  }, [text, holdMs]);
  const flash = useCallback((message) => setText(String(message || "")), []);
  const node = text ? (
    <div className="ok-note" role="status" onClick={() => setText("")} title="Click to dismiss"
         style={{ position: "fixed", right: 24, bottom: 24, zIndex: 60, maxWidth: 460, margin: 0, cursor: "pointer",
                  boxShadow: "0 6px 20px rgba(0,0,0,0.18)" }}>
      {text}
    </div>
  ) : null;
  return [node, flash];
}
