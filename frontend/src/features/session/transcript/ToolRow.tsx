import { type ReactNode, useState } from "react";
import type { SessionEvent } from "../../../api";
import { COMMAND_TOOLS, commandOutcome, editDiffs, isEditTool } from "../../../lib/diffs";
import { summarize, truncate } from "../../../lib/format";
import { DiffStat, DiffView, startsOpen } from "./DiffView";

interface ToolRowProps {
  name: string;
  input: Record<string, any>;
  projectPath: string;
  result?: SessionEvent;
  denied: boolean;
  pending: boolean;
  // Shown under the result when the row is open (a subagent's steps).
  children?: ReactNode;
}

/**
 * The skill a tool call used, if any: Claude's Skill tool, or Codex and the local model reading a SKILL.md
 * (that is how they load a skill).
 */
function usedSkill(name: string, input: Record<string, any>): string | null {
  if (name === "Skill" && typeof input.skill === "string") return input.skill;
  const target = [input.file_path, input.path, input.command].find(
    (v) => typeof v === "string" && /SKILL\.md/i.test(v),
  );
  if (!target) return null;
  const parts = (target as string).replace(/["']/g, "").split(/[\\/]/);
  const at = parts.findIndex((part) => /^SKILL\.md/i.test(part));
  return at > 0 ? parts[at - 1] : null;
}

export function ToolRow({ name, input, projectPath, result, denied, pending, children }: ToolRowProps) {
  const failed = !!result?.payload.is_error;
  const state = denied ? "denied" : failed ? "failed" : result ? "done" : pending ? "running" : "done";
  const edit = isEditTool(name, input ?? {});
  const diffs = edit ? editDiffs(name, input ?? {}, result) : [];
  // An edit that was refused or failed changed nothing, so its diff is only shown on request.
  const showDiff = edit && !denied && !failed && diffs.some((d) => d.diff !== null);
  // A one-file edit opens with its row, small ones by default; a patch to several files is open,
  // with a dropdown per file.
  const multiFile = showDiff && diffs.length > 1;
  // null until the user clicks: the default follows the diff, which can arrive after the row.
  const [toggled, setToggled] = useState<boolean | null>(null);
  const open = toggled ?? (showDiff && (multiFile || startsOpen(diffs)));
  const setOpen = (value: boolean) => setToggled(value);
  const outcome = COMMAND_TOOLS.includes(name) && result ? commandOutcome(result) : null;
  const resultText = result && <ResultText content={result.payload.content} />;
  const skill = usedSkill(name, input ?? {});

  return (
    <div className="row tool">
      <button type="button" className="tool-summary" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className={`tool-dot tool-${state}`} aria-hidden="true" />
        <span className="tool-name">{skill ? "Used skill" : name}</span>
        <span className="tool-arg">{skill ?? summarize(input, projectPath)}</span>
        {showDiff && <DiffStat diffs={diffs} />}
        {outcome && outcome.exitCode !== 0 && !denied && (
          <span className="tool-exit">{outcome.exitCode === null ? "failed" : `exit ${outcome.exitCode}`}</span>
        )}
        {denied && <span className="tool-flag">denied: needs approval</span>}
        <span className="tool-toggle" aria-hidden="true">
          {open ? "▾" : "▸"}
        </span>
      </button>
      {showDiff && open && (
        <div className="tool-preview">
          <DiffView diffs={diffs} projectPath={projectPath} collapsible={multiFile} showPaths={multiFile} />
        </div>
      )}
      {outcome && !open && !denied && outcome.output && (
        <OutputPreview output={outcome.output} failed={outcome.exitCode !== 0} />
      )}
      {/* A successful edit's diff above is all there is to show, unless it started a subagent. */}
      {open && (!showDiff || children) && (
        <div className="tool-body">
          {outcome && !denied ? (
            <>
              <div className="tool-label">Command</div>
              <pre className="tool-detail">{input.command}</pre>
              <div className="tool-label">
                Output{outcome.exitCode !== null ? ` · exit code ${outcome.exitCode}` : ""}
              </div>
              <pre className="tool-detail">{truncate(outcome.output || "(no output)", 20000)}</pre>
            </>
          ) : edit ? (
            <>
              {!showDiff && <DiffView diffs={diffs} projectPath={projectPath} />}
              {/* The diff says what a successful edit did; the result text only matters when it didn't. */}
              {!showDiff && resultText}
            </>
          ) : (
            <>
              <div className="tool-label">Input</div>
              <pre className="tool-detail">{JSON.stringify(input, null, 2)}</pre>
              {resultText}
            </>
          )}
          {children}
        </div>
      )}
    </div>
  );
}

function ResultText({ content }: { content: string }) {
  return (
    <>
      <div className="tool-label">Result</div>
      <pre className="tool-detail">{truncate(content || "(empty)", 4000)}</pre>
    </>
  );
}

const PREVIEW_LINES = 4;

/**
 * A few lines of a command's output under its row: the start, and for a failed command also
 * the end, since an error can be at either.
 */
function OutputPreview({ output, failed }: { output: string; failed: boolean }) {
  const lines = output.split("\n").map((line) => truncate(line, 300));
  const head = lines.length <= PREVIEW_LINES ? lines : lines.slice(0, failed ? PREVIEW_LINES / 2 : PREVIEW_LINES - 1);
  const tail = failed && lines.length > PREVIEW_LINES ? lines.slice(-PREVIEW_LINES / 2) : [];
  const more = lines.length - head.length - tail.length;
  return (
    <div className={`tool-output-preview${failed ? " failed" : ""}`}>
      <pre>{head.join("\n")}</pre>
      {more > 0 && (
        <div className="tool-output-more">
          … {more} more line{more === 1 ? "" : "s"}
        </div>
      )}
      {tail.length > 0 && <pre>{tail.join("\n")}</pre>}
    </div>
  );
}
