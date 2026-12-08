// Copies of report templates.
//
// 2026-12-07, asked: "on the reports page we don't have an option to
// duplicate (fully) a report, like import, export and save template".
// Pure functions, so the copy can be checked without a browser
// (scripts/test_report_template_duplicate.mjs).

// "Name (copy)", then "Name (copy) 2", ... - never a name already in use,
// so the copy cannot be mistaken for the original in a schedule's list.
export function uniqueCopyName(name, takenNames) {
  const taken = new Set((takenNames || []).map((n) => String(n || "").trim().toLowerCase()));
  const base = `${String(name || "").trim() || "Untitled report"} (copy)`;
  let out = base;
  for (let n = 2; taken.has(out.toLowerCase()); n += 1) out = `${base} ${n}`;
  return out;
}

// The save payload for a copy of what is in the editor: every section and
// every sibling key of the definition, under no id (the server assigns one)
// and a new name. The definition is cloned so the copy shares nothing with
// the template still open; section ids are kept - they only have to be
// unique inside one template, and anything that points at a section by id
// keeps pointing at the same section in the copy.
export function buildTemplateCopy(draft, templates) {
  const definition = JSON.parse(JSON.stringify(draft?.definition || {}));
  if (!Array.isArray(definition.sections)) definition.sections = [];
  return {
    id: "",
    name: uniqueCopyName(draft?.name, (templates || []).map((t) => t?.name)),
    description: String(draft?.description || ""),
    definition,
  };
}
