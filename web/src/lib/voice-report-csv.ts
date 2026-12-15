import fs from "node:fs";

// Python's csv.writer quotes commas, quotes and embedded newlines in transcripts.
export function* voiceReportRows(file: string) {
  if (!fs.existsSync(file)) return;
  const text = fs.readFileSync(file, "utf8").replace(/^\uFEFF/, "");
  let headers: string[] = [], row: string[] = [], field = "", quoted = false;
  for (let i = 0; i <= text.length; i++) {
    const ch = text[i];
    if (ch === '"') {
      if (quoted && text[i + 1] === '"') { field += '"'; i++; }
      else quoted = !quoted;
    } else if (ch === undefined || (!quoted && (ch === "," || ch === "\n" || ch === "\r"))) {
      row.push(field);
      field = "";
      if (ch === ",") continue;
      if (ch === "\r" && text[i + 1] === "\n") i++;
      if (!headers.length) headers = row;
      else if (/^\d+$/.test(row[1])) yield {headers, row};
      row = [];
    } else field += ch;
  }
}
