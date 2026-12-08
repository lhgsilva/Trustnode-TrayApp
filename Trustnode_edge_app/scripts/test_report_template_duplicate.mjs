// A report template can be duplicated, whole, and a success is said out loud.
//
// 2026-12-07, reported: "on the reports page we don't have an option to
// duplicate (fully) a report" and "on the schedule reports the duplication
// fully of the schedule is not working".
//
// The second was working and silent: the pages reported "Duplicated as ..."
// through onNotify, and the app shows only type "error" from it.
//
//     node scripts/test_report_template_duplicate.mjs

import { readFileSync } from "node:fs";
import { buildTemplateCopy, uniqueCopyName } from "../frontend/src/components/Reports/reportCopy.js";

let pass = 0;
const fail = [];
function check(name, ok, detail = "") {
  if (ok) { pass += 1; } else { fail.push(name); }
  console.log(`  ${ok ? "PASS" : "FAIL"}  ${name}${detail ? "  - " + detail : ""}`);
}
const src = (rel) => readFileSync(new URL("../frontend/src/" + rel, import.meta.url), "utf8");

console.log("report template: duplicate");

const draft = {
  id: "tpl-1",
  name: "Shift report",
  description: "per shift",
  definition: {
    page: { size: "A4", orientation: "landscape" },
    data_filter: { logic: "all", rules: [{ tag: "RUN", op: "==", value: "1" }] },
    sections: [
      { id: "sec-a", type: "header", title: "Shift", pills: [{ id: "p1", text: "{Line}" }] },
      { id: "sec-b", type: "chart", series: [{ id: "s1", tag_name: "T1" }, { id: "s2", tag_name: "T2" }],
        trigger: { start_section: "sec-a" } },
      { id: "sec-c", type: "table", rows: [["a", "b"], ["c", "d"]] },
    ],
  },
};
const before = JSON.stringify(draft);
const templates = [{ id: "tpl-1", name: "Shift report" }, { id: "tpl-2", name: "shift report (COPY)" }];
const copy = buildTemplateCopy(draft, templates);

check("the copy has no id, so the server creates a new template", copy.id === "");
check("the copy has a name nobody is using", copy.name === "Shift report (copy) 2", copy.name);
check("the description is copied", copy.description === "per shift");
check("every section is copied, in order, with everything in it",
      JSON.stringify(copy.definition.sections) === JSON.stringify(draft.definition.sections));
check("what is stored beside the sections is copied too",
      JSON.stringify(copy.definition.page) === JSON.stringify(draft.definition.page)
      && JSON.stringify(copy.definition.data_filter) === JSON.stringify(draft.definition.data_filter));
copy.definition.sections[0].pills[0].text = "changed";
copy.definition.page.size = "Letter";
check("editing the copy cannot change the original", JSON.stringify(draft) === before);
check("a template with no sections still copies",
      Array.isArray(buildTemplateCopy({ id: "x", name: "", definition: {} }, []).definition.sections)
      && buildTemplateCopy({ id: "x", name: "" }, []).name === "Untitled report (copy)");
check("names: first copy", uniqueCopyName("A", ["A"]) === "A (copy)");
check("names: third copy", uniqueCopyName("A", ["A", "A (copy)", "a (copy) 2"]) === "A (copy) 3");

const designer = src("components/Reports/ReportTemplateDesigner.jsx");
check("the builder has a Duplicate button",
      /onClick=[{]handleDuplicate[}]/.test(designer) && />\s*[{]duplicating \? "Duplicating…" : "Duplicate"[}]/.test(designer));
check("  which saves the copy built above",
      /saveReportTemplate[(]buildTemplateCopy[(]draft, templates[)][)]/.test(designer));

console.log("");
console.log("a success is shown by the page that did the work");
const app = src("App.jsx");
const appShowsSuccess = /n[?][.]type === "success"/.test(app);
for (const [file, label] of [["components/Reports/ScheduledReportsManager.jsx", "schedules / generated reports"],
                             ["components/Reports/ReportTemplateDesigner.jsx", "report builder"]]) {
  const text = src(file);
  const silent = (text.match(/onNotify[?]?[.]?[(][{]\s*type: "(success|info)"/g) || []).length;
  check(label + ": no success goes only to the app's error banner",
        appShowsSuccess || silent === 0, silent + " message(s) nobody would see");
  check(label + ": the note is rendered", /[{]okNote[}]/.test(text) && /useOkNote[(][)]/.test(text));
}
check("schedule duplicate says what it made",
      /flashOk[(]`Duplicated as "[$][{]name[}]"/.test(src("components/Reports/ScheduledReportsManager.jsx")));

console.log("");
console.log("  " + pass + " passed, " + fail.length + " failed");
for (const f of fail) console.log("    FAILED: " + f);
process.exit(fail.length ? 1 : 0);
